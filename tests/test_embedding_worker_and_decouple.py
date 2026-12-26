"""测试 ChunkerWorker 与 EmbeddingWorker 彻底解耦及限速退避机制。"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.llm.errors import LLMRateLimitError
from src.workers.chunker_worker import ChunkerWorker
from src.workers.embedding_worker import EmbeddingWorker


class _DummySessionFactory:
    def __init__(self, session=None):
        self.session = session or SimpleNamespace()

    @asynccontextmanager
    async def __call__(self):
        yield self.session

    @asynccontextmanager
    async def begin(self):
        yield self.session


@pytest.mark.asyncio
async def test_chunker_worker_always_creates_null_embedding_chunks_for_bm25():
    now = datetime.now(UTC)
    msgs = [
        SimpleNamespace(
            id=i,
            message_id=100 + i,
            user_id=1000 + i,
            full_name=f"User{i}",
            username=f"u{i}",
            text=f"消息内容 {i}",
            reply_to_message_id=None,
            created_at=now - timedelta(minutes=10 - i * 0.1),
        )
        for i in range(1, 26)
    ]

    msg_repo = SimpleNamespace(
        get_unchunked_chat_ids=AsyncMock(return_value=[-1001]),
        get_unchunked_stats=AsyncMock(return_value=(25, msgs[-1].created_at)),
        get_unchunked_batch=AsyncMock(return_value=msgs),
        mark_messages_chunked=AsyncMock(),
    )
    chunk_repo = SimpleNamespace(create_chunk=AsyncMock())
    chat_repo = SimpleNamespace(get_chat=AsyncMock(return_value=SimpleNamespace(timezone="Asia/Shanghai")))

    worker = ChunkerWorker(
        session_factory=_DummySessionFactory(),
        message_repo=msg_repo,
        chunk_repo=chunk_repo,
        chat_repo=chat_repo,
    )
    created = await worker.run_once()
    assert created == 1
    chunk_repo.create_chunk.assert_awaited_once()
    kwargs = chunk_repo.create_chunk.call_args.kwargs
    assert kwargs["embedding"] is None
    assert kwargs["search_text"]
    msg_repo.mark_messages_chunked.assert_awaited_once()


@pytest.mark.asyncio
async def test_embedding_worker_skips_when_disabled_and_backfills_when_enabled():
    chunk_items = [
        SimpleNamespace(id=10, chat_id=-1001, start_message_id=1, end_message_id=5),
        SimpleNamespace(id=9, chat_id=-1001, start_message_id=6, end_message_id=10),
    ]
    chunk_repo = SimpleNamespace(
        get_unembedded_chunks=AsyncMock(side_effect=[chunk_items, []]),
        hydrate_chunks=AsyncMock(return_value={10: "最近对话 A", 9: "最近对话 B"}),
        update_chunk_embeddings=AsyncMock(return_value=2),
    )

    disabled_svc = SimpleNamespace(is_enabled=False, is_configured=True, get_embeddings=AsyncMock())
    w_disabled = EmbeddingWorker(
        session_factory=_DummySessionFactory(),
        embedding_service=disabled_svc,
        chunk_repo=chunk_repo,
        recent_days=90,
    )
    assert await w_disabled.run_once() == 0
    disabled_svc.get_embeddings.assert_not_awaited()

    enabled_svc = SimpleNamespace(
        is_enabled=True,
        is_configured=True,
        get_embeddings=AsyncMock(return_value=[[0.1, 0.2], [0.3, 0.4]]),
    )
    w_enabled = EmbeddingWorker(
        session_factory=_DummySessionFactory(),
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
    call_args = chunk_repo.get_unembedded_chunks.call_args.kwargs
    assert call_args["cutoff_time"] is not None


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
        session_factory=_DummySessionFactory(),
        embedding_service=rate_limited_svc,
        chunk_repo=chunk_repo,
        recent_days=None,
    )
    assert await worker.run_once() == 0
    assert worker._consecutive_failures == 1
    # 退避期间再次 run_once 不再调用上游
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
        session_factory=_DummySessionFactory(),
        embedding_service=svc,
        chunk_repo=chunk_repo,
        recent_days=None,
    )
    assert await worker.run_once() == 0
    chunk_repo.update_chunk_embeddings.assert_not_awaited()

