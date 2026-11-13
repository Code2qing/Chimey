"""Unit-of-Work 短会话与异步并发隔离回归测试。"""

import asyncio
import sqlite3
import sys
import types
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import ReactionTypeEmoji
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.bot.dispatcher import create_dispatcher
from src.bot.handlers.chat import handle_message_reaction
from src.services.search import HybridSearchService
from src.services.tools.memory import exec_search_episodic_memory_uow
from src.workers.chunker_worker import ChunkerWorker
from tests.conftest import FakeRedis, FakeSessionFactory


class _MiniAsyncCursor:
    def __init__(self, cur: sqlite3.Cursor) -> None:
        self._cur = cur

    def __getattr__(self, name: str):
        return getattr(self._cur, name)

    async def execute(self, *args, **kwargs):
        return self._cur.execute(*args, **kwargs)

    async def executemany(self, *args, **kwargs):
        return self._cur.executemany(*args, **kwargs)

    async def fetchone(self):
        return self._cur.fetchone()

    async def fetchall(self):
        return self._cur.fetchall()

    async def fetchmany(self, *args, **kwargs):
        return self._cur.fetchmany(*args, **kwargs)

    async def close(self):
        return self._cur.close()


class _MiniAsyncConn:
    def __init__(self, raw: sqlite3.Connection) -> None:
        self._raw = raw
        self._thread = types.SimpleNamespace(daemon=False)

    def __getattr__(self, name: str):
        return getattr(self._raw, name)

    async def create_function(self, *args, **kwargs):
        return self._raw.create_function(*args, **kwargs)

    async def cursor(self):
        return _MiniAsyncCursor(self._raw.cursor())

    async def execute(self, *args, **kwargs):
        return _MiniAsyncCursor(self._raw.execute(*args, **kwargs))

    async def commit(self):
        return self._raw.commit()

    async def rollback(self):
        return self._raw.rollback()

    async def close(self):
        return self._raw.close()

    def stop(self) -> None:
        pass

    def __await__(self):
        async def _ready():
            return self

        return _ready().__await__()


def _install_sqlite_async_module(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = types.ModuleType("aiosqlite")
    for attr in dir(sqlite3):
        if "Error" in attr or attr in ("Warning", "sqlite_version", "sqlite_version_info", "paramstyle", "Binary"):
            setattr(mod, attr, getattr(sqlite3, attr))
    mod.Connection = _MiniAsyncConn
    mod.Cursor = _MiniAsyncCursor
    mod.connect = lambda database, **kw: _MiniAsyncConn(sqlite3.connect(database, check_same_thread=False))
    monkeypatch.setitem(sys.modules, "aiosqlite", mod)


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
async def test_real_async_sessionmaker_read_and_concurrent_isolation(monkeypatch, tmp_path):
    """验证真实 async_sessionmaker 读操作零 commit，且并发协程互不干扰。"""
    _install_sqlite_async_module(monkeypatch)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'read.db'}")
    commits = 0

    def _count_commit(conn):
        nonlocal commits
        commits += 1

    event.listen(engine.sync_engine, "commit", _count_commit)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)"))
        await conn.execute(text("INSERT INTO items (name) VALUES ('alpha'), ('beta')"))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    commits_before_reads = commits

    async def _read_all() -> list[str]:
        async with factory() as session:
            await asyncio.sleep(0.01)
            res = await session.execute(text("SELECT name FROM items ORDER BY id"))
            return list(res.scalars().all())

    results = await asyncio.gather(*(_read_all() for _ in range(5)))
    assert all(r == ["alpha", "beta"] for r in results)
    assert commits == commits_before_reads
    await engine.dispose()


@pytest.mark.asyncio
async def test_real_async_sessionmaker_begin_rollback_leaves_factory_healthy(monkeypatch, tmp_path):
    """验证 .begin() 异常自动回滚后不会污染后续会话（无 PendingRollbackError）。"""
    _install_sqlite_async_module(monkeypatch)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'write.db'}")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE ledger (id INTEGER PRIMARY KEY, tag TEXT)"))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _failing_write() -> None:
        async with factory.begin() as session:
            await session.execute(text("INSERT INTO ledger (tag) VALUES ('should_rollback')"))
            raise RuntimeError("simulated handler failure")

    async def _succeeding_write() -> None:
        await asyncio.sleep(0.01)
        async with factory.begin() as session:
            await session.execute(text("INSERT INTO ledger (tag) VALUES ('committed')"))

    res = await asyncio.gather(_failing_write(), _succeeding_write(), return_exceptions=True)
    assert isinstance(res[0], RuntimeError) and res[1] is None

    async with factory() as session:
        rows = list((await session.execute(text("SELECT tag FROM ledger ORDER BY id"))).scalars().all())
    assert rows == ["committed"]
    await engine.dispose()


@pytest.mark.asyncio
async def test_search_uow_closes_db_strictly_outside_embedding_and_rerank():
    """验证长期记忆检索 UoW：Embedding -> 关库前 Stage-1 -> 关库后 Rerank HTTP。"""
    timeline: list[str] = []

    class _FakeEmbed:
        async def get_query_embedding(self, query: str) -> list[float]:
            timeline.append("embed:http")
            return [0.1, 0.2]

    chunk_repo = AsyncMock()
    row = MagicMock(id=1, raw_content="c1", start_time=datetime(2026, 1, 1, tzinfo=UTC), end_time=datetime(2026, 1, 1, tzinfo=UTC))
    chunk_repo.vector_search.side_effect = lambda **kw: timeline.append("db:vector") or [row]
    chunk_repo.trgm_search.side_effect = lambda **kw: timeline.append("db:trgm") or [MagicMock(id=2, raw_content="c2", start_time=row.start_time, end_time=row.end_time)]

    search_svc = HybridSearchService(embedding_service=_FakeEmbed(), chunk_repo=chunk_repo, rerank_enabled=True, rerank_api_key="rk")
    search_svc._second_stage_rerank = AsyncMock(side_effect=lambda **kw: timeline.append("rerank:http") or kw["candidates"])  # type: ignore[method-assign]

    factory = _TrackedUoWFactory(timeline, AsyncMock())
    await exec_search_episodic_memory_uow(factory, chat_id=-1001, query="测试", search_service=search_svc, user_repo=AsyncMock())

    assert timeline.index("embed:http") < timeline.index("read:enter")
    assert timeline.index("read:exit") < timeline.index("rerank:http")


@pytest.mark.asyncio
async def test_chunker_worker_separates_read_embedding_write_sessions():
    """验证 ChunkerWorker 严格按 读库关闭 -> Embedding HTTP -> 写库事务 执行。"""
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
    embed_svc = AsyncMock()
    embed_svc.get_embedding.side_effect = lambda txt: timeline.append("embed:http") or [0.5, 0.6]

    factory = _TrackedUoWFactory(timeline, AsyncMock())
    worker = ChunkerWorker(session_factory=factory, embedding_service=embed_svc, message_repo=msg_repo, chunk_repo=chunk_repo, chat_repo=chat_repo)
    assert await worker.process_chat_chunks(-1001) == 1
    assert timeline.index("read:exit") < timeline.index("embed:http") < timeline.index("write:enter")
    assert timeline.index("write:commit") < timeline.index("write:exit")


def test_create_dispatcher_wires_session_factory_without_db_middleware():
    """验证 create_dispatcher 将 session_factory 注入工作流数据并移除 DatabaseSessionMiddleware。"""
    sentinel_factory = MagicMock()
    dp = create_dispatcher(session_factory=sentinel_factory, redis_client=FakeRedis())
    assert dp["session_factory"] is sentinel_factory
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
    assert factory.rollback_count == 1
