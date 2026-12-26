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
        chat_id=123,
        start_message_id=1,
        end_message_id=5,
        start_time=datetime(2026, 9, 18, 10, 0),
        end_time=datetime(2026, 9, 18, 10, 5),
    )
    vec_res = MagicMock()
    vec_res.fetchall.return_value = [vec_row]

    # 模拟 BM25 文本检索结果
    bm25_row = MagicMock(
        id=2,
        chat_id=123,
        start_message_id=6,
        end_message_id=10,
        start_time=datetime(2026, 9, 18, 11, 0),
        end_time=datetime(2026, 9, 18, 11, 5),
        bm25_score=-3.2,
    )
    bm25_res = MagicMock()
    bm25_res.fetchall.return_value = [bm25_row]

    hydrate_rows = [
        MagicMock(
            chunk_id=1,
            message_id=1,
            reply_to_message_id=None,
            user_id=101,
            full_name="Alice",
            username="alice",
            current_full_name="Alice",
            current_username="alice",
            text="Chunk 1 content",
            created_at=datetime(2026, 9, 18, 10, 0),
        ),
        MagicMock(
            chunk_id=2,
            message_id=6,
            reply_to_message_id=None,
            user_id=102,
            full_name="Bob",
            username="bob",
            current_full_name="Bob",
            current_username="bob",
            text="Chunk 2 content",
            created_at=datetime(2026, 9, 18, 11, 0),
        ),
    ]
    hydrate_res = MagicMock()
    hydrate_res.fetchall.return_value = hydrate_rows

    mock_session.execute.side_effect = [MagicMock(), vec_res, bm25_res, hydrate_res]

    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_base="https://api.siliconflow.cn/v1",
        rerank_api_key="fake-key",
        rerank_model="siliconflow/BAAI/bge-reranker-v2-m3",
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
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(return_value=fake_rerank_response),
    )

    with patch("src.services.rerank.get_shared_http_client", return_value=mock_client):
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
        chat_id=123,
        start_message_id=1,
        end_message_id=5,
        start_time=datetime(2026, 9, 18, 10, 0),
        end_time=datetime(2026, 9, 18, 10, 5),
    )
    vec_res = MagicMock()
    vec_res.fetchall.return_value = [vec_row]

    bm25_res = MagicMock()
    bm25_res.fetchall.return_value = []

    hydrate_row = MagicMock(
        chunk_id=1,
        message_id=1,
        reply_to_message_id=None,
        user_id=101,
        full_name="Alice",
        username="alice",
        current_full_name="Alice",
        current_username="alice",
        text="Chunk 1 content",
        created_at=datetime(2026, 9, 18, 10, 0),
    )
    hydrate_res = MagicMock()
    hydrate_res.fetchall.return_value = [hydrate_row]

    mock_session.execute.side_effect = [MagicMock(), vec_res, bm25_res, hydrate_res]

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
    """高可用测试：当外部 Embedding API 发生故障或配额耗尽时，系统自动优雅降级为纯 pg_textsearch BM25 全文检索"""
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

    # 模拟 BM25 关键词检索依然能找到结果
    bm25_chunk = MagicMock()
    bm25_chunk.id = 100
    bm25_chunk.chat_id = 123
    bm25_chunk.start_message_id = 1
    bm25_chunk.end_message_id = 5
    bm25_chunk.start_time = datetime(2026, 9, 15, 10, 0)
    bm25_chunk.end_time = datetime(2026, 9, 15, 10, 15)
    mock_chunk_repo.bm25_search.return_value = [bm25_chunk]
    mock_chunk_repo.hydrate_chunks.return_value = {
        100: "PostgreSQL pg_textsearch BM25 正常命中的内容"
    }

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

    # 验证降级成功：成功拿到了 BM25 返回的候选，业务完全不受影响
    assert len(results) == 1
    assert results[0]["id"] == 100
    assert "BM25" in results[0]["content"]
    # 验证 vector_search 在 embedding 失败时被跳过
    mock_chunk_repo.vector_search.assert_not_called()
    mock_chunk_repo.bm25_search.assert_called_once()


@pytest.mark.asyncio
async def test_search_with_time_range_filter():
    """测试带有 start_time 和 end_time 参数时的向量与文本检索过滤"""
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()
    mock_embedding = AsyncMock()
    mock_embedding.get_embedding = AsyncMock(return_value=[0.1] * 1024)
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

    mock_chunk_repo.vector_search.return_value = []
    mock_chunk_repo.bm25_search.return_value = []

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
    mock_chunk_repo.bm25_search.assert_called_once_with(
        session=mock_session,
        chat_id=999,
        query="Docker 优化",
        limit=25,
        participant_user_id=None,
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
    mock_chunk_repo.bm25_search.return_value = []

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


@pytest.mark.asyncio
async def test_cloudflare_workers_ai_rerank():
    """验证 Cloudflare Workers AI Rerank 协议适配 (URL、contexts 结构、result/id/score 解析与截断)"""
    mock_embedding = AsyncMock()
    mock_embedding.get_query_embedding = AsyncMock(return_value=[0.1] * 1024)

    search_service = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_base="https://api.cloudflare.com/client/v4/accounts/test-account/ai/run",
        rerank_model="@cf/baai/bge-reranker-base",
        rerank_api_key="cf-test-token",
        rerank_enabled=True,
    )

    candidates = [
        {"id": 101, "raw_content": "文档 0：关于机器学习"},
        {"id": 102, "raw_content": "文档 1：关于网络爬虫"},
        {"id": 103, "raw_content": "文档 2：关于 PostgreSQL 数据库"},
    ]

    # 模拟 Cloudflare Workers AI 实测真实返回格式：result 包含 response 列表与 usage 字段
    fake_cf_response = {
        "result": {
            "response": [
                {"id": 2, "score": 0.98},  # 文档 2 最相关
                {"id": 0, "score": 0.45},  # 文档 0 次之
                {"id": 1, "score": 0.12},  # 文档 1 最不相关
            ],
            "usage": {
                "prompt_tokens": 30,
                "completion_tokens": 0,
                "total_tokens": 30,
                "neurons": 0.0084,
            },
        },
        "success": True,
        "errors": [],
        "messages": [],
    }

    mock_client = AsyncMock()
    mock_post_resp = MagicMock(status_code=200)
    mock_post_resp.raise_for_status = MagicMock()
    mock_post_resp.json = MagicMock(return_value=fake_cf_response)
    mock_client.post.return_value = mock_post_resp

    with patch("src.services.rerank.get_shared_http_client", return_value=mock_client):
        reranked = await search_service._second_stage_rerank(
            query="数据库优化",
            candidates=candidates,
            top_n=2,
        )

        # 1. 验证发出的请求参数是否符合 Cloudflare 规范
        mock_client.post.assert_called_once()
        call_args, call_kwargs = mock_client.post.call_args
        called_url = call_args[0]
        called_json = call_kwargs["json"]
        called_headers = call_kwargs["headers"]

        # 验证 URL 包含模型路径
        assert (
            called_url
            == "https://api.cloudflare.com/client/v4/accounts/test-account/ai/run/@cf/baai/bge-reranker-base"
        )
        # 验证 Authorization Header
        assert called_headers["Authorization"] == "Bearer cf-test-token"
        # 验证 payload 结构是 query + contexts: [{"text": ...}]，且无标准协议的 documents/model
        assert called_json["query"] == "数据库优化"
        assert called_json["contexts"] == [
            {"text": "文档 0：关于机器学习"},
            {"text": "文档 1：关于网络爬虫"},
            {"text": "文档 2：关于 PostgreSQL 数据库"},
        ]
        assert "documents" not in called_json
        assert "model" not in called_json

        # 2. 验证结果解析：正确映射回 candidates 并按 score 降序截断为 top_n=2
        assert len(reranked) == 2
        assert reranked[0]["id"] == 103  # id 2 对应的文档 2
        assert reranked[0]["relevance_score"] == 0.98
        assert reranked[1]["id"] == 101  # id 0 对应的文档 0
        assert reranked[1]["relevance_score"] == 0.45


@pytest.mark.asyncio
async def test_cloudflare_workers_ai_url_normalization():
    """验证不同格式的 Cloudflare api_base URL 均能正确标准化拼装"""
    mock_embedding = AsyncMock()

    # Case A: api_base 仅写到 /accounts/{id}/ai
    service_a = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_base="https://api.cloudflare.com/client/v4/accounts/my-acc/ai",
        rerank_model="@cf/baai/bge-reranker-base",
        rerank_api_key="token",
    )
    # Case B: api_base 已经包含完整模型
    service_b = HybridSearchService(
        embedding_service=mock_embedding,
        rerank_api_base="https://api.cloudflare.com/client/v4/accounts/my-acc/ai/run/@cf/baai/bge-reranker-base",
        rerank_model="@cf/baai/bge-reranker-base",
        rerank_api_key="token",
    )

    mock_client = AsyncMock()
    mock_resp = MagicMock(status_code=200, raise_for_status=MagicMock(), json=MagicMock(return_value={"result": []}))
    mock_client.post.return_value = mock_resp

    with patch("src.services.rerank.get_shared_http_client", return_value=mock_client):
        await service_a._second_stage_rerank("q", [{"id": 1, "raw_content": "c"}])
        assert (
            mock_client.post.call_args[0][0]
            == "https://api.cloudflare.com/client/v4/accounts/my-acc/ai/run/@cf/baai/bge-reranker-base"
        )

        mock_client.post.reset_mock()
        await service_b._second_stage_rerank("q", [{"id": 1, "raw_content": "c"}])
        assert (
            mock_client.post.call_args[0][0]
            == "https://api.cloudflare.com/client/v4/accounts/my-acc/ai/run/@cf/baai/bge-reranker-base"
        )


@pytest.mark.asyncio
async def test_hybrid_search_timing_logs(caplog):
    """测试两阶段检索的执行耗时日志输出"""
    mock_session = AsyncMock()
    mock_chunk_repo = AsyncMock()

    chunk1 = MagicMock(id=1, chat_id=12345, start_message_id=1, end_message_id=5, start_time=datetime(2026, 9, 15, 10, 0), end_time=datetime(2026, 9, 15, 10, 5))
    chunk2 = MagicMock(id=2, chat_id=12345, start_message_id=6, end_message_id=10, start_time=datetime(2026, 9, 15, 11, 0), end_time=datetime(2026, 9, 15, 11, 5))
    mock_chunk_repo.vector_search.return_value = [chunk1]
    mock_chunk_repo.bm25_search.return_value = [chunk2]
    mock_chunk_repo.hydrate_chunks.return_value = {1: "向量召回结果", 2: "文本召回结果"}

    mock_embedding = AsyncMock()
    mock_embedding.get_query_embedding.return_value = [0.1] * 1024

    service = HybridSearchService(
        embedding_service=mock_embedding,
        chunk_repo=mock_chunk_repo,
        rerank_enabled=True,
        rerank_api_base="https://api.siliconflow.cn/v1",
        rerank_api_key="test-key",
        rerank_model="test-reranker",
    )

    fake_rerank_resp = {
        "results": [
            {"index": 0, "relevance_score": 0.99},
            {"index": 1, "relevance_score": 0.88},
        ]
    }
    mock_client = AsyncMock()
    mock_client.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(return_value=fake_rerank_resp),
    )

    import logging

    with caplog.at_level(logging.INFO), patch("src.services.rerank.get_shared_http_client", return_value=mock_client):
        results = await service.search(
            session=mock_session,
            chat_id=12345,
            query="测试混合搜索",
            first_stage_limit=5,
            final_limit=2,
        )

    assert len(results) == 2
    log_text = caplog.text
    assert "🔍 [HybridSearch Stage-1] Chat: 12345" in log_text
    assert "Embed:" in log_text
    assert "PgVector:" in log_text
    assert "BM25:" in log_text
    assert "🎯 [HybridSearch Stage-2] Chat: 12345" in log_text
    assert "Model: test-reranker" in log_text
    assert "🏁 [HybridSearch Done] Chat: 12345" in log_text
