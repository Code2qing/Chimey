"""SQLAlchemy 语义回归锚点（非 PR #22 行为钉子）。

本文件两条 SQLite 测试只验证 SQLAlchemy async_sessionmaker 本身的语义
（读零 commit、回滚后 factory 健康），在 PR #22 之前就原样通过、不含任何
src 代码；随 PR #22 从 tests/test_session_uow.py 拆到独立文件，避免与真正
的 PR 行为测试混在一起。同文件的 M8 测试用真实 session 覆盖脱离会话 ORM
对象的读写边界。
"""

import sqlite3
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.exc import DetachedInstanceError

from src.db.models import Base, Chat
from src.db.repositories import ChatRepository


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


@pytest.mark.asyncio
async def test_real_async_sessionmaker_read_and_concurrent_isolation(monkeypatch, tmp_path):
    """验证真实 async_sessionmaker 读操作零 commit，且并发协程互不干扰。"""
    import asyncio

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
    import asyncio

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
async def test_detached_chat_from_get_chat_or_alert_reads_columns_but_not_relations(
    monkeypatch, tmp_path
):
    """M8 回归（真实 session）：_get_chat_or_alert 返回的脱离会话 Chat，
    列属性会话外可读、未预加载的关系属性访问报 DetachedInstanceError。
    渲染层只读列属性的前提就钉在这里；后续任何一处新增关系属性访问都会先红。"""
    from src.bot.handlers.admin.utils import _get_chat_or_alert

    _install_sqlite_async_module(monkeypatch)
    db_path = tmp_path / "m8.db"
    sync_engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.tables["chats"].create(sync_engine)
    sync_engine.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = ChatRepository()
    async with factory.begin() as session:
        session.add(Chat(chat_id=-1001, title="回归群", timezone="Asia/Shanghai"))

    cb = MagicMock()
    cb.answer = AsyncMock()
    chat = await _get_chat_or_alert(cb, factory, -1001, repo)
    assert chat is not None
    # 会话已关闭：列属性仍可读
    assert chat.chat_id == -1001
    assert chat.title == "回归群"
    assert chat.timezone == "Asia/Shanghai"
    cb.answer.assert_not_called()
    # 未预加载的关系属性会话外访问必须报错（而非静默返回空值或懒加载成功）
    for rel in ("messages", "chunks", "bot_account"):
        with pytest.raises(DetachedInstanceError):
            getattr(chat, rel)
    await engine.dispose()
