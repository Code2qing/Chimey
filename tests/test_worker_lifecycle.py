"""后台常驻 Worker 统一可中断停止机制（StoppableWorkerMixin）回归测试。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.workers.chunker_worker import ChunkerWorker
from src.workers.embedding_worker import EmbeddingWorker
from src.workers.ingestion_worker import StreamIngestionWorker
from src.workers.proactive_worker import ProactiveWorker
from src.workers.user_memory_worker import UserMemoryWorker
from tests.conftest import FakeSessionFactory


async def _assert_stops_promptly(worker, coro, entered: asyncio.Event) -> None:
    """启动 Worker 后台任务，待首轮执行后触发 stop()，断言在 0.3s 内优雅退出。"""
    task = asyncio.create_task(coro)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    await asyncio.sleep(0)  # 让循环进入 _wait_or_stop 等待态

    t0 = time.monotonic()
    worker.stop()
    await asyncio.wait_for(task, timeout=0.5)
    assert time.monotonic() - t0 < 0.3


@pytest.mark.asyncio
async def test_polling_workers_wake_immediately_on_stop():
    """UserMemory/Chunker/Embedding Worker 在长轮询睡眠中均应被 stop() 毫秒级唤醒退出。"""
    workers = [
        UserMemoryWorker(session_factory=FakeSessionFactory(AsyncMock()), poll_interval=3600.0),
        ChunkerWorker(session_factory=FakeSessionFactory(AsyncMock()), poll_interval=60.0),
        EmbeddingWorker(session_factory=FakeSessionFactory(AsyncMock()), poll_interval=60.0),
    ]
    for worker in workers:
        entered = asyncio.Event()

        async def _fake_run_once(ev: asyncio.Event = entered) -> int:
            ev.set()
            return 0

        worker.run_once = _fake_run_once  # type: ignore[method-assign]
        await _assert_stops_promptly(worker, worker.run(), entered)


@pytest.mark.asyncio
async def test_proactive_worker_stream_loop_retries_setup_group_and_drain(fake_redis):
    """Stream 启动期 Redis 异常时重试 setup_group，成功后执行 drain_pending 与消费循环。"""
    from unittest.mock import MagicMock

    evaluator = MagicMock()
    evaluator.group_name = "proactive_radar_group"
    evaluator.setup_group = AsyncMock(side_effect=[ConnectionError("redis down"), None])
    evaluator.drain_pending = AsyncMock(return_value=2)
    worker = ProactiveWorker(
        redis_client=fake_redis,
        session_factory=FakeSessionFactory(AsyncMock()),
        poll_interval=0.01,
        stream_evaluator=evaluator,
    )
    worker._wait_or_stop = AsyncMock(return_value=False)  # type: ignore[method-assign]

    async def _stop_after_consume():
        worker.running = False
        return 0

    evaluator.consume_once = AsyncMock(side_effect=_stop_after_consume)
    worker.running = True
    await worker._run_stream_loop()
    assert evaluator.setup_group.await_count == 2
    assert evaluator.drain_pending.await_count == 1
    assert evaluator.consume_once.await_count == 1


@pytest.mark.asyncio
async def test_proactive_and_ingestion_workers_wake_immediately_on_stop():
    """ProactiveWorker 双循环与 StreamIngestionWorker 异常退避均可被 stop() 立即唤醒。"""
    redis_mock = AsyncMock()
    stream_eval = AsyncMock()
    stream_eval.group_name = "proactive_eval_group"
    stream_eval.setup_group = AsyncMock()
    stream_eval.drain_pending = AsyncMock(return_value=0)
    stream_eval.stop = lambda: None

    delayed_entered = asyncio.Event()
    stream_entered = asyncio.Event()

    async def _stream_fail(*_args, **_kwargs) -> int:
        stream_entered.set()
        raise RuntimeError("transient redis error")

    stream_eval.consume_once.side_effect = _stream_fail

    proactive = ProactiveWorker(
        session_factory=FakeSessionFactory(AsyncMock()),
        redis_client=redis_mock,
        poll_interval=60.0,
        stream_evaluator=stream_eval,
    )

    async def _proactive_once() -> int:
        delayed_entered.set()
        return 0

    proactive.run_once = _proactive_once  # type: ignore[method-assign]
    task = asyncio.create_task(proactive.start())
    await asyncio.wait_for(asyncio.gather(delayed_entered.wait(), stream_entered.wait()), timeout=1.0)
    await asyncio.sleep(0)
    t0 = time.monotonic()
    proactive.stop()
    await asyncio.wait_for(task, timeout=0.5)
    assert time.monotonic() - t0 < 0.3

    # StreamIngestionWorker 异常退避等待可被 stop() 立即打断
    ing_entered = asyncio.Event()
    ingestion = StreamIngestionWorker(
        redis_client=redis_mock,
        session_factory=FakeSessionFactory(AsyncMock()),
    )
    ingestion.setup_group = AsyncMock()  # type: ignore[method-assign]
    ingestion.drain_pending = AsyncMock(return_value=0)  # type: ignore[method-assign]

    async def _ingest_fail(*_args, **_kwargs) -> int:
        ing_entered.set()
        raise RuntimeError("transient error")

    ingestion.process_batch = _ingest_fail  # type: ignore[method-assign]
    await _assert_stops_promptly(ingestion, ingestion.run(), ing_entered)


@pytest.mark.asyncio
async def test_user_memory_worker_stops_between_chats_in_run_once():
    """run_once 遍历多群中途收到 stop() 时，不再继续处理后续群组。"""
    chat_repo = AsyncMock()
    chat_repo.list_auto_background_memory_chats.return_value = [
        SimpleNamespace(chat_id=-1001),
        SimpleNamespace(chat_id=-1002),
    ]
    um_repo = AsyncMock()
    um_repo.expire_stale_memories.return_value = 0

    worker = UserMemoryWorker(
        session_factory=FakeSessionFactory(AsyncMock()),
        chat_repo=chat_repo,
        um_repo=um_repo,
    )
    processed: list[int] = []

    async def _process_one(chat) -> int:
        processed.append(int(chat.chat_id))
        worker.stop()
        return 1

    worker.process_chat_once = _process_one  # type: ignore[method-assign]
    applied = await worker.run_once()
    assert applied == 1
    assert processed == [-1001]
