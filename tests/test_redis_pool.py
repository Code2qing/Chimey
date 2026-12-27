"""Redis 阻塞连接池装配与 Dispatcher 独立 FSM 存储池回归测试。"""

import pytest
import redis.asyncio as aioredis
from aiogram.fsm.storage.redis import RedisStorage

import src.bot.dispatcher as bot_dispatcher
import tests.conftest as test_conftest
from src.config import settings


@pytest.fixture
def _detach_global_routers():
    from src.bot.handlers.admin import admin_router
    from src.bot.handlers.chat import chat_router
    from src.bot.handlers.group_memory import group_memory_router
    from src.bot.handlers.persona import persona_router
    from src.bot.handlers.report import report_router
    from src.bot.handlers.user_memory import user_memory_router

    routers = (
        admin_router,
        persona_router,
        user_memory_router,
        group_memory_router,
        report_router,
        chat_router,
    )

    def _detach():
        for r in routers:
            parent = r._parent_router
            if parent is not None and r in parent.sub_routers:
                parent.sub_routers.remove(r)
            r._parent_router = None

    _detach()
    yield
    _detach()


@pytest.mark.asyncio
async def test_create_redis_client_uses_blocking_connection_pool():
    """验证 create_redis_client 使用 BlockingConnectionPool、正确连接参数并托管关闭。"""
    client = test_conftest._ORIG_CREATE_REDIS_CLIENT()
    try:
        pool = client.connection_pool
        assert isinstance(pool, aioredis.BlockingConnectionPool)
        assert pool.max_connections == settings.REDIS_MAX_CONNECTIONS
        assert pool.timeout == settings.REDIS_POOL_TIMEOUT
        assert client.auto_close_connection_pool is True
        assert pool.connection_kwargs.get("encoding") == "utf-8"
        assert pool.connection_kwargs.get("decode_responses") is False
        assert pool.connection_kwargs.get("host") == settings.REDIS_HOST
        assert pool.connection_kwargs.get("port") == settings.REDIS_PORT
        assert pool.connection_kwargs.get("db") == 0
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_create_dispatcher_wires_blocking_pool_into_redis_storage_and_closes_cleanly(
    monkeypatch, fake_session_factory, mock_bot, _detach_global_routers
):
    """验证 create_dispatcher 在传入真实 aioredis.Redis 时为 RedisStorage 装配独立的 BlockingConnectionPool 并可在停机时关闭。"""
    monkeypatch.setattr(bot_dispatcher, "create_redis_client", test_conftest._ORIG_CREATE_REDIS_CLIENT)
    shared_business_client = test_conftest._ORIG_CREATE_REDIS_CLIENT()
    dp = bot_dispatcher.create_dispatcher(
        session_factory=fake_session_factory,
        redis_client=shared_business_client,
    )
    try:
        assert isinstance(dp.storage, RedisStorage)
        assert dp.storage.redis is not shared_business_client
        assert isinstance(dp.storage.redis.connection_pool, aioredis.BlockingConnectionPool)
        await dp.emit_shutdown(bot=mock_bot)
    finally:
        await shared_business_client.aclose()
