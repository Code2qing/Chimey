"""验证测试期间 PostgreSQL 全局硬隔离与兜底 SessionFactory 接管。"""

import asyncpg
import pytest

import src.db.session as db_session
from src.bot.utils.chat_status import get_or_elect_chat_bot


@pytest.mark.asyncio
async def test_forbid_real_postgres_connection():
    """测试期间任何真实 asyncpg.connect 与未 mock 的默认 engine 建连必须立即被拦截。"""
    with pytest.raises(AssertionError, match="测试期间禁止连接真实 PostgreSQL"):
        await asyncpg.connect(host="127.0.0.1", port=5432, database="chimey")

    with pytest.raises(AssertionError, match="测试期间禁止连接真实 PostgreSQL"):
        async with db_session.engine.connect():
            pass


@pytest.mark.asyncio
async def test_default_async_session_factory_routes_to_offline_fallback(fake_redis):
    """未传 session_factory 时应自动走离线 FakeSessionFactory，绝不落入真实数据库。"""
    elected = await get_or_elect_chat_bot(
        fake_redis,
        -100987654,
        current_bot_id=4242,
        title="Must Not Hit Real DB",
    )
    assert elected == 4242
    assert db_session.async_session_factory.read_count >= 1
    assert db_session.async_session_factory.commit_count == 1
