"""测试 EmbeddingWorker 开关/未配置跳过、限速退避与在途模型切换防污染机制。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.llm.errors import LLMRateLimitError
from src.workers.embedding_worker import EmbeddingWorker
from tests.conftest import FakeSessionFactory


@pytest.mark.asyncio
async def test_embedding_worker_skips_when_disabled_or_unconfigured_and_backfills_when_enabled():
    chunk_items = [
        SimpleNamespace(id=10, chat_id=-1001, start_message_id=1, end_message_id=5),
        SimpleNamespace(id=9, chat_id=-1001, start_message_id=6, end_message_id=10),
    ]
    chunk_repo = SimpleNamespace(
        get_unembedded_chunks=AsyncMock(side_effect=[chunk_items, []]),
        hydrate_chunks=AsyncMock(return_value={10: "最近对话 A", 9: "最近对话 B"}),
        update_chunk_embeddings=AsyncMock(return_value=2),
    )

    for disabled_svc in (
        SimpleNamespace(is_enabled=False, is_configured=True, get_embeddings=AsyncMock()),
        SimpleNamespace(is_enabled=True, is_configured=False, get_embeddings=AsyncMock()),
    ):
        w_skip = EmbeddingWorker(
            session_factory=FakeSessionFactory(),
            embedding_service=disabled_svc,
            chunk_repo=chunk_repo,
            recent_days=90,
        )
        assert await w_skip.run_once() == 0
        disabled_svc.get_embeddings.assert_not_awaited()
    chunk_repo.get_unembedded_chunks.assert_not_awaited()

    enabled_svc = SimpleNamespace(
        is_enabled=True,
        is_configured=True,
        get_embeddings=AsyncMock(return_value=[[0.1, 0.2], [0.3, 0.4]]),
    )
    w_enabled = EmbeddingWorker(
        session_factory=FakeSessionFactory(),
        embedding_service=enabled_svc,
        chunk_repo=chunk_repo,
        batch_size=8,
        max_batches_per_tick=2,
        recent_days=90,
    )
    done = await w_enabled.run_once()
    assert done == 2
    enabled_svc.get_embeddings.assert_awaited_once_with(["最近对话 A", "最近对话 B"])
    chunk_repo.update_chunk_embeddings.assert_awaited_once()
    assert chunk_repo.get_unembedded_chunks.call_args.kwargs["cutoff_time"] is not None


@pytest.mark.asyncio
async def test_embedding_worker_backs_off_on_rate_limit():
    chunk_repo = SimpleNamespace(
        get_unembedded_chunks=AsyncMock(
            return_value=[SimpleNamespace(id=1, chat_id=-1001, start_message_id=1, end_message_id=2)]
        ),
        hydrate_chunks=AsyncMock(return_value={1: "hi"}),
        update_chunk_embeddings=AsyncMock(),
    )
    rate_limited_svc = SimpleNamespace(
        is_enabled=True,
        is_configured=True,
        get_embeddings=AsyncMock(side_effect=LLMRateLimitError("429")),
    )
    worker = EmbeddingWorker(
        session_factory=FakeSessionFactory(),
        embedding_service=rate_limited_svc,
        chunk_repo=chunk_repo,
        recent_days=None,
    )
    assert await worker.run_once() == 0
    assert worker._consecutive_failures == 1
    assert await worker.run_once() == 0
    assert rate_limited_svc.get_embeddings.await_count == 1


@pytest.mark.asyncio
async def test_embedding_worker_discards_writeback_if_model_changed_mid_flight():
    """M1 回归：批量向量化在途期间模型切换时，丢弃旧模型向量不污染新向量空间。"""
    chunk_repo = SimpleNamespace(
        get_unembedded_chunks=AsyncMock(
            return_value=[SimpleNamespace(id=1, chat_id=-1001, start_message_id=1, end_message_id=2)]
        ),
        hydrate_chunks=AsyncMock(return_value={1: "hello"}),
        update_chunk_embeddings=AsyncMock(return_value=1),
    )
    svc = SimpleNamespace(
        is_enabled=True,
        is_configured=True,
        model="old-model",
        api_base="https://api.example.com/v1",
    )

    async def _embed_and_switch(texts):
        svc.model = "new-model"
        return [[0.1, 0.2]]

    svc.get_embeddings = AsyncMock(side_effect=_embed_and_switch)
    worker = EmbeddingWorker(
        session_factory=FakeSessionFactory(),
        embedding_service=svc,
        chunk_repo=chunk_repo,
        recent_days=None,
    )
    assert await worker.run_once() == 0
    chunk_repo.update_chunk_embeddings.assert_not_awaited()
