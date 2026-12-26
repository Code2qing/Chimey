"""Unit-of-Work 短会话与异步并发隔离回归测试。

注：两条纯 SQLite 语义测试（读零 commit、回滚后 factory 健康）已拆到
tests/test_sqlalchemy_session_semantics.py，并注明为"SQLAlchemy 语义回归
锚点"而非 PR 行为钉子（M13）。
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import ReactionTypeEmoji
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.dispatcher import create_dispatcher
from src.bot.handlers.chat import handle_message_reaction
from src.services.search import HybridSearchService
from src.services.tools.memory import exec_search_episodic_memory_uow
from src.workers.chunker_worker import ChunkerWorker
from tests.conftest import FakeRedis, FakeSessionFactory


class _TrackedUoWFactory:
    """记录读/写会话进出时序的跟踪工厂，验证外部 HTTP/Redis 严格不持有活跃 DB 会话。"""

    def __init__(self, timeline: list[str], inner_session: AsyncSession | AsyncMock) -> None:
        self.timeline = timeline
        self.inner = inner_session
        self.enter_count = 0

    def _ctx(self, kind: str):
        parent = self

        class _Ctx:
            async def __aenter__(self):
                parent.enter_count += 1
                parent.timeline.append(f"{kind}:enter")
                return parent.inner

            async def __aexit__(self, exc_type, exc_val, exc_tb):
                if kind == "write" and exc_type is None:
                    parent.timeline.append("write:commit")
                elif kind == "write":
                    parent.timeline.append("write:rollback")
                parent.timeline.append(f"{kind}:exit")

        return _Ctx()

    def __call__(self):
        return self._ctx("read")

    def begin(self):
        return self._ctx("write")


@pytest.mark.asyncio
async def test_search_uow_closes_db_strictly_outside_embedding_and_rerank():
    """验证长期记忆检索 UoW：Embedding -> 关库前 Stage-1 -> 关库后 Rerank HTTP。"""
    timeline: list[str] = []

    class _FakeEmbed:
        async def get_query_embedding(self, query: str) -> list[float]:
            timeline.append("embed:http")
            return [0.1, 0.2]

    chunk_repo = AsyncMock()
    row = MagicMock(id=1, chat_id=-1001, start_message_id=1, end_message_id=5, start_time=datetime(2026, 1, 1, tzinfo=UTC), end_time=datetime(2026, 1, 1, tzinfo=UTC))
    chunk_repo.vector_search.side_effect = lambda **kw: timeline.append("db:vector") or [row]
    chunk_repo.bm25_search.side_effect = lambda **kw: timeline.append("db:bm25") or [MagicMock(id=2, chat_id=-1001, start_message_id=6, end_message_id=10, start_time=row.start_time, end_time=row.end_time)]
    chunk_repo.hydrate_chunks.side_effect = lambda *a, **kw: timeline.append("db:hydrate") or {1: "c1", 2: "c2"}

    search_svc = HybridSearchService(
        embedding_service=_FakeEmbed(),
        chunk_repo=chunk_repo,
        rerank_enabled=True,
        rerank_api_base="https://api.example.com/v1",
        rerank_api_key="rk",
        rerank_model="test-rerank",
    )
    search_svc._second_stage_rerank = AsyncMock(side_effect=lambda **kw: timeline.append("rerank:http") or kw["candidates"])  # type: ignore[method-assign]

    factory = _TrackedUoWFactory(timeline, AsyncMock())
    result = await exec_search_episodic_memory_uow(factory, chat_id=-1001, query="测试", search_service=search_svc, user_repo=AsyncMock())

    assert timeline.index("embed:http") < timeline.index("read:enter")
    assert timeline.index("db:hydrate") < timeline.index("read:exit")
    assert timeline.index("read:exit") < timeline.index("rerank:http")
    # M14：只断言时序不够——返回 [] 也能过；须断言真实返回了 Stage-1 的两条候选
    assert isinstance(result, list) and len(result) == 2
    assert {r["chunk_id"] for r in result} == {1, 2}
    assert {r["content"] for r in result} == {"c1", "c2"}


@pytest.mark.asyncio
async def test_chunker_worker_separates_read_embedding_write_sessions():
    """验证 ChunkerWorker 读写分离，且 EmbeddingWorker 严格按 读库关闭 -> Embedding HTTP -> 写库事务 执行。"""
    from src.workers.embedding_worker import EmbeddingWorker

    timeline: list[str] = []
    msg = MagicMock(id=1, message_id=10, user_id=7, full_name="U", username="u", text="hello", reply_to_message_id=None, created_at=datetime(2026, 1, 1, tzinfo=UTC))

    msg_repo = AsyncMock()
    msg_repo.get_unchunked_stats.side_effect = lambda *a, **kw: timeline.append("db:stats") or (25, msg.created_at)
    msg_repo.get_unchunked_batch.side_effect = lambda *a, **kw: timeline.append("db:batch") or [msg]
    msg_repo.mark_messages_chunked.side_effect = lambda *a, **kw: timeline.append("db:mark")
    chunk_repo = AsyncMock()
    chunk_repo.create_chunk.side_effect = lambda **kw: timeline.append("db:create_chunk")
    chat_repo = AsyncMock()
    chat_repo.get_chat.return_value = MagicMock(timezone="Asia/Shanghai")

    factory = _TrackedUoWFactory(timeline, AsyncMock())
    worker = ChunkerWorker(session_factory=factory, message_repo=msg_repo, chunk_repo=chunk_repo, chat_repo=chat_repo)
    assert await worker.process_chat_chunks(-1001) == 1
    assert timeline.index("read:exit") < timeline.index("write:enter")
    assert timeline.index("write:commit") < timeline.index("write:exit")

    # EmbeddingWorker UoW：读库(拉块 + 批量回查)关闭 -> 批量 Embedding HTTP -> 写库事务提交
    embed_timeline: list[str] = []
    emb_chunk_repo = AsyncMock()
    emb_chunk_repo.get_unembedded_chunks.side_effect = lambda *a, **kw: embed_timeline.append("db:fetch") or [MagicMock(id=1, chat_id=-1001, start_message_id=1, end_message_id=5)]
    emb_chunk_repo.hydrate_chunks.side_effect = lambda *a, **kw: embed_timeline.append("db:hydrate") or {1: "hello"}
    emb_chunk_repo.update_chunk_embeddings.side_effect = lambda *a, **kw: embed_timeline.append("db:update") or 1
    embed_svc = AsyncMock()
    embed_svc.is_enabled = True
    embed_svc.is_configured = True
    embed_svc.get_embeddings.side_effect = lambda texts: embed_timeline.append("embed:http") or [[0.5, 0.6]]

    emb_factory = _TrackedUoWFactory(embed_timeline, AsyncMock())
    emb_worker = EmbeddingWorker(
        session_factory=emb_factory,
        embedding_service=embed_svc,
        chunk_repo=emb_chunk_repo,
        batch_size=8,
        max_batches_per_tick=1,
    )
    assert await emb_worker.run_once() == 1
    assert embed_timeline.index("read:exit") < embed_timeline.index("embed:http") < embed_timeline.index("write:enter")
    assert embed_timeline.index("write:commit") < embed_timeline.index("write:exit")


def test_create_dispatcher_wires_session_factory_without_db_middleware():
    """验证 create_dispatcher 将 session_factory 与 redis_client 注入工作流数据，不掺入无状态业务服务与 DatabaseSessionMiddleware。"""
    sentinel_factory = MagicMock()
    fake_redis = FakeRedis()
    dp = create_dispatcher(session_factory=sentinel_factory, redis_client=fake_redis)
    assert dp["session_factory"] is sentinel_factory
    assert dp["redis_client"] is fake_redis
    assert "agent_service" not in dp.workflow_data
    assert "memory_service" not in dp.workflow_data
    names = [type(mw).__name__ for mw in dp.update.outer_middleware]
    assert "DatabaseSessionMiddleware" not in names


@pytest.mark.asyncio
async def test_handle_message_reaction_short_circuits_and_commits_before_redis():
    """验证正向表情跳过 DB；负向累计达 3 次时先提交 DB 再同步 Redis 缓存。"""
    timeline: list[str] = []
    factory = _TrackedUoWFactory(timeline, AsyncMock())
    pos_event = MagicMock(
        chat=MagicMock(id=-1001, type="group"), message_id=99,
        old_reaction=[], new_reaction=[ReactionTypeEmoji(emoji="👍")],
    )
    await handle_message_reaction(pos_event, factory, chat_repo=AsyncMock(), message_repo=AsyncMock(), redis_client=FakeRedis())
    assert factory.enter_count == 0

    fake_redis = FakeRedis()
    fake_redis.data["tg:chat:-1001:proactive_enabled"] = "1"
    orig_set = fake_redis.set
    orig_pipeline = fake_redis.pipeline

    def _pipe_with_count_3():
        pipe = orig_pipeline()
        pipe.execute = AsyncMock(return_value=[0, 1, 3, True])
        return pipe

    async def _tracked_set(k, v, *a, **kw):
        if k.endswith(":proactive_enabled"):
            timeline.append("redis:disable_proactive")
        return await orig_set(k, v, *a, **kw)

    fake_redis.pipeline = _pipe_with_count_3  # type: ignore[method-assign]
    fake_redis.set = _tracked_set  # type: ignore[method-assign]

    c_repo = AsyncMock()
    c_repo.update_proactive_config.side_effect = lambda *a, **kw: timeline.append("db:update_chat")
    m_repo = AsyncMock()
    m_repo.is_message_from_self.return_value = True
    neg_event = MagicMock(
        chat=MagicMock(id=-1001, type="supergroup"), message_id=100,
        old_reaction=[], new_reaction=[ReactionTypeEmoji(emoji="👎")],
    )
    await handle_message_reaction(neg_event, factory, chat_repo=c_repo, message_repo=m_repo, redis_client=fake_redis)
    assert timeline.index("db:update_chat") < timeline.index("write:commit") < timeline.index("redis:disable_proactive")
    assert fake_redis.data["tg:chat:-1001:proactive_enabled"] == "0"


@pytest.mark.asyncio
async def test_apply_negative_feedback_penalty_skips_redis_penalty_on_db_error(fake_redis):
    """DB 事务失败时，不应提前写入静默惩罚或关闭主动开关缓存"""
    from src.bot.handlers.chat_helpers import apply_negative_feedback_penalty

    factory = FakeSessionFactory()
    c_repo = AsyncMock()
    c_repo.update_proactive_config.side_effect = RuntimeError("db error")

    with pytest.raises(RuntimeError, match="db error"):
        await apply_negative_feedback_penalty(factory, c_repo, fake_redis, -1001)

    assert "tg:proactive:penalty:-1001" not in fake_redis.data
    assert "tg:chat:-1001:proactive_enabled" not in fake_redis.data
    # M1 回归：DB 写失败时 ZREM 补偿已删掉本次刚写入的负反馈成员，zset 不留残留
    assert fake_redis.sorted_sets.get("tg:proactive:neg_feedbacks:-1001", {}) == {}
    assert factory.rollback_count == 1


@pytest.mark.asyncio
async def test_fake_session_factory_issues_distinct_sessions_and_tracks_close():
    """S3 回归：每次 __call__/begin() 返回不同的 session 对象（读/写不再共用），
    退出记 close；写事务干净退出记 commit、带异常退出记 rollback 不记 commit。"""
    factory = FakeSessionFactory()
    async with factory() as read_session:
        pass
    async with factory.begin() as write_session:
        pass
    assert read_session is not write_session
    assert read_session in factory.read_sessions
    assert write_session in factory.write_sessions
    assert read_session not in factory.write_sessions
    assert write_session not in factory.read_sessions
    assert factory.read_count == 1
    assert factory.begin_count == 1
    assert factory.commit_count == 1
    assert factory.rollback_count == 0
    assert factory.close_count == 2
    assert factory.closed_sessions == [read_session, write_session]

    # 写事务内抛错：记 rollback 不记 commit，close 照记
    with pytest.raises(RuntimeError, match="boom"):
        async with factory.begin():
            raise RuntimeError("boom")
    assert factory.rollback_count == 1
    assert factory.commit_count == 1
    assert factory.close_count == 3
