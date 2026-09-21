from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.search import HybridSearchService
from src.services.tools import exec_search_episodic_memory


@pytest.mark.asyncio
async def test_search_first_stage_and_rerank():
    mock_session = AsyncMock()

    # 模拟向量检索结果
    vec_row = MagicMock(
        id=1,
        raw_content="Chunk 1 content",
        start_time=datetime(2026, 9, 18, 10, 0),
        end_time=datetime(2026, 9, 18, 10, 5),
    )
    vec_res = MagicMock()
    vec_res.fetchall.return_value = [vec_row]

    # 模拟文本模糊检索结果
    trgm_row = MagicMock(
        id=2,
        raw_content="Chunk 2 content",
        start_time=datetime(2026, 9, 18, 11, 0),
        end_time=datetime(2026, 9, 18, 11, 5),
    )
    trgm_res = MagicMock()
    trgm_res.fetchall.return_value = [trgm_row]

    mock_session.execute.side_effect = [vec_res, trgm_res]

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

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

    vec_row = MagicMock(
        id=1,
        raw_content="Chunk 1 content",
        start_time=datetime(2026, 9, 18, 10, 0),
        end_time=datetime(2026, 9, 18, 10, 5),
    )
    vec_res = MagicMock()
    vec_res.fetchall.return_value = [vec_row]

    trgm_res = MagicMock()
    trgm_res.fetchall.return_value = []

    mock_session.execute.side_effect = [vec_res, trgm_res]

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_key="fake-key",
        rerank_enabled=True,
    )

    # 模拟 Rerank API 抛出超时异常
    with patch.object(
        search_service, "_second_stage_rerank", side_effect=TimeoutError("Connection timed out")
    ):
        results = await search_service.search(
            session=mock_session,
            chat_id=123,
            query="向量库",
            final_limit=1,
        )

        # 降级成功，返回了粗排结果，没有抛出异常崩溃
        assert len(results) == 1
        assert results[0]["id"] == 1


@pytest.mark.asyncio
async def test_embedding_failure_graceful_degradation():
    """高可用测试：当外部 Embedding API 发生故障或配额耗尽时，系统自动优雅降级为纯 pg_trgm 全文检索"""
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    mock_embedding = AsyncMock()

    # 模拟 Embedding 服务彻底宕机或报错
    mock_embedding.get_embedding.side_effect = RuntimeError(
        "Embedding provider 500 error / Quota exceeded"
    )
    mock_embedding.get_query_embedding.side_effect = RuntimeError(
        "Embedding provider 500 error / Quota exceeded"
    )

    # 模拟 pg_trgm 关键词检索依然能找到结果
    trgm_chunk = MagicMock()
    trgm_chunk.id = 100
    trgm_chunk.raw_content = "PostgreSQL pg_trgm 正常命中的内容"
    trgm_chunk.start_time = datetime(2026, 9, 15, 10, 0)
    trgm_chunk.end_time = datetime(2026, 9, 15, 10, 15)
    mock_chunk_repo.trgm_search.return_value = [trgm_chunk]

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        chunk_repo=mock_chunk_repo,
        rerank_enabled=False,
    )

    # 执行检索，确保绝不抛出 RuntimeError 崩溃
    results = await search_service.search(
        session=mock_session,
        chat_id=123,
        query="关键词检索测试",
        final_limit=5,
    )

    # 验证降级成功：成功拿到了 pg_trgm 返回的候选，业务完全不受影响
    assert len(results) == 1
    assert results[0]["id"] == 100
    assert "pg_trgm" in results[0]["raw_content"]
    # 验证 vector_search 在 embedding 失败时被跳过
    mock_chunk_repo.vector_search.assert_not_called()
    mock_chunk_repo.trgm_search.assert_called_once()


@pytest.mark.asyncio
async def test_search_with_time_range_filter():
    """测试带有 start_time 和 end_time 参数时的向量与文本检索过滤"""
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

    mock_chunk_repo.vector_search.return_value = []
    mock_chunk_repo.trgm_search.return_value = []

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        chunk_repo=mock_chunk_repo,
        rerank_enabled=False,
    )

    st = datetime(2026, 9, 1, 0, 0)
    et = datetime(2026, 9, 10, 23, 59)

    await search_service.search(
        session=mock_session,
        chat_id=999,
        query="Docker 优化",
        start_time=st,
        end_time=et,
    )

    mock_chunk_repo.vector_search.assert_called_once_with(
        session=mock_session,
        chat_id=999,
        query_vector=[0.1] * 1024,
        limit=25,
        participant_user_id=None,
        start_time=st,
        end_time=et,
    )
    mock_chunk_repo.trgm_search.assert_called_once_with(
        session=mock_session,
        chat_id=999,
        query="Docker 优化",
        limit=25,
        participant_user_id=None,
        alias_names=None,
        start_time=st,
        end_time=et,
    )


@pytest.mark.asyncio
async def test_exec_search_episodic_memory_tool_with_time():
    """测试 exec_search_episodic_memory 工具层传递时间参数"""
    mock_session = AsyncMock()
    mock_search = AsyncMock()
    mock_search.search.return_value = [
        {
            "id": 10,
            "raw_content": "[2026-09-02 10:00:00] Alice: Docker",
            "start_time": datetime(2026, 9, 2, 10, 0),
            "end_time": datetime(2026, 9, 2, 10, 5),
        }
    ]

    res = await exec_search_episodic_memory(
        session=mock_session,
        chat_id=123,
        query="Docker",
        start_time="2026-09-01T00:00:00+08:00",
        end_time="2026-09-05T23:59:59+08:00",
        search_service=mock_search,
    )

    assert len(res) == 1
    assert res[0]["chunk_id"] == 10
    mock_search.search.assert_called_once()
    kwargs = mock_search.search.call_args.kwargs
    assert kwargs["start_time"] is not None
    assert kwargs["end_time"] is not None


@pytest.mark.asyncio
async def test_search_calls_get_query_embedding():
    """验证 HybridSearchService 在检索时优先调用 get_query_embedding 以注入任务 Instruct 前缀"""
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    mock_chunk_repo.vector_search.return_value = []
    mock_chunk_repo.trgm_search.return_value = []

    mock_embedding = AsyncMock()
    mock_embedding.get_query_embedding.return_value = [0.2] * 1024

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        chunk_repo=mock_chunk_repo,
        rerank_enabled=False,
    )

    await search_service.search(
        session=mock_session,
        chat_id=123,
        query="如何配置 Redis?",
        final_limit=5,
    )

    mock_embedding.get_query_embedding.assert_called_once_with("如何配置 Redis?")
    mock_chunk_repo.vector_search.assert_called_once()


@pytest.mark.asyncio
async def test_embedding_service_query_instruction_formatting():
    """验证 EmbeddingService 的 format_query_text 和 get_query_embedding 逻辑"""
    from src.services.embedding import EmbeddingService, clean_embedding_text

    custom_inst = "Instruct: 检索相关对话分块\nQuery: "
    service = EmbeddingService(query_instruction=custom_inst)

    # 1. 正常带有 instruct
    formatted = service.format_query_text("  明天开会时间？  ")
    assert formatted == "Instruct: 检索相关对话分块\nQuery: 明天开会时间？"

    # 2. 覆盖自定义 instruct
    override = service.format_query_text("明天开会时间？", instruction="Custom: ")
    assert override == "Custom: 明天开会时间？"

    # 3. 关闭 instruct (置空)
    empty_service = EmbeddingService(query_instruction="")
    assert empty_service.format_query_text("明天开会时间？") == "明天开会时间？"

    # 4. 验证 clean_embedding_text 保留必要换行
    cleaned = clean_embedding_text("Instruct: xxx\nQuery: yyy\n\n\n")
    assert cleaned == "Instruct: xxx\nQuery: yyy"

    # 5. 验证 get_query_embedding 触发了底层 get_embedding
    with patch.object(service, "get_embedding", new_callable=AsyncMock) as mock_get_emb:
        mock_get_emb.return_value = [0.1] * 1024
        res = await service.get_query_embedding("测试查询")
        mock_get_emb.assert_called_once_with("Instruct: 检索相关对话分块\nQuery: 测试查询")
        assert len(res) == 1024
