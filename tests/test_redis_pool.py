"""Redis 阻塞连接池、Dispatcher FSM 并发突刺与启动轮询并发限制的回归测试。"""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio as aioredis
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import Update
from pydantic import ValidationError
from redis.asyncio.connection import Connection

import src.bot.dispatcher as bot_dispatcher
import tests.conftest as test_conftest
from src.config import Settings, settings


class _FakeAsyncConnection(Connection):
    """纯内存伪 Redis TCP 连接，用于测试 BlockingConnectionPool 的并发排队与连接复用上限。"""

    created_count = 0
    active_connect_calls = 0
    max_concurrent_connects = 0

    @classmethod
    def reset_stats(cls) -> None:
        cls.created_count = 0
        cls.active_connect_calls = 0
        cls.max_concurrent_connects = 0

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        type(self).created_count += 1
        self._connected = False
        self._last_cmd = b""

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        if self._connected:
            return
        type(self).active_connect_calls += 1
        type(self).max_concurrent_connects = max(
            type(self).max_concurrent_connects, type(self).active_connect_calls
        )
        try:
            await asyncio.sleep(0.01)
            self._connected = True
        finally:
            type(self).active_connect_calls -= 1

    async def can_read(self) -> bool:
        return False

    async def send_command(self, *args, **kwargs) -> None:
        self._last_cmd = str(args[0]).encode() if args else b""
        await asyncio.sleep(0.005)

    async def read_response(self, **kwargs):
        return None

    async def disconnect(self, **kwargs) -> None:
        self._connected = False


@pytest.fixture(autouse=True)
def _reset_fake_conn_stats():
    _FakeAsyncConnection.reset_stats()
    yield
    _FakeAsyncConnection.reset_stats()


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
async def test_create_redis_client_aclose_closes_pool_and_disconnects():
    """验证通过 Redis.from_pool 创建的客户端调用 aclose() 时会关闭底层阻塞连接池并断开连接。"""
    client = test_conftest._ORIG_CREATE_REDIS_CLIENT()
    pool = client.connection_pool
    fake_conn = _FakeAsyncConnection()
    fake_conn._connected = True
    pool._available_connections.append(fake_conn)

    aclose_spy = AsyncMock(wraps=pool.aclose)
    pool.aclose = aclose_spy  # type: ignore[method-assign]

    await client.aclose()

    aclose_spy.assert_awaited_once()
    assert fake_conn.is_connected is False


@pytest.mark.asyncio
async def test_blocking_pool_queues_concurrent_burst_without_max_connections_error():
    """验证高并发突发请求超过 max_connections 时会排队复用连接，不抛出 MaxConnectionsError。"""
    pool = aioredis.BlockingConnectionPool(
        connection_class=_FakeAsyncConnection,
        max_connections=5,
        timeout=2.0,
    )
    client = aioredis.Redis.from_pool(pool)
    try:
        results = await asyncio.gather(*(client.get(f"fsm:key:{i}") for i in range(50)))
        assert len(results) == 50
        assert all(r is None for r in results)
        assert 1 <= _FakeAsyncConnection.created_count <= 5
        assert 1 <= _FakeAsyncConnection.max_concurrent_connects <= 5
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_blocking_pool_raises_connection_error_on_timeout():
    """验证连接池耗尽且超过 timeout 时抛出 ConnectionError，而非无限挂起。"""
    pool = aioredis.BlockingConnectionPool(
        connection_class=_FakeAsyncConnection,
        max_connections=1,
        timeout=0.05,
    )
    client = aioredis.Redis.from_pool(pool)
    conn = await pool.get_connection()
    try:
        with pytest.raises(aioredis.ConnectionError, match="No connection available"):
            await client.get("fsm:blocked")
    finally:
        await pool.release(conn)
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


@pytest.mark.asyncio
async def test_dispatcher_fsm_storage_handles_concurrent_update_burst_without_max_connections_error(
    fake_session_factory, fake_redis, mock_bot, _detach_global_routers
):
    """回归原报错链路：50 个 Update 同时经过 FSMContextMiddleware -> RedisStorage.get_state 时排队复用 5 条连接，零 MaxConnectionsError。"""
    storage_pool = aioredis.BlockingConnectionPool(
        connection_class=_FakeAsyncConnection,
        max_connections=5,
        timeout=2.0,
    )
    storage_redis = aioredis.Redis.from_pool(storage_pool)
    storage = RedisStorage(redis=storage_redis, state_ttl=60 * 60 * 24)
    dp = bot_dispatcher.create_dispatcher(
        session_factory=fake_session_factory,
        redis_client=fake_redis,
        storage=storage,
    )

    # 预置群非激活缓存，避免进入 DB 回源，专注压测 Dispatcher + FSMContextMiddleware + RedisStorage 链路
    await fake_redis.set("tg:chat:-100123:is_active", "0")

    def _build_update(idx: int) -> Update:
        return Update.model_validate(
            {
                "update_id": 1000 + idx,
                "message": {
                    "message_id": 2000 + idx,
                    "date": int(datetime.now(UTC).timestamp()),
                    "chat": {"id": -100123, "type": "supergroup", "title": "压测群"},
                    "from": {"id": 5000 + idx, "is_bot": False, "first_name": f"U{idx}"},
                    "text": f"hello {idx}",
                },
            },
            context={"bot": mock_bot},
        )

    aclose_spy = AsyncMock(wraps=storage_pool.aclose)
    storage_pool.aclose = aclose_spy  # type: ignore[method-assign]

    try:
        results = await asyncio.gather(
            *(dp.feed_update(mock_bot, _build_update(i)) for i in range(50)),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        assert errors == []
        assert 1 <= _FakeAsyncConnection.created_count <= 5
        assert 1 <= _FakeAsyncConnection.max_concurrent_connects <= 5
    finally:
        await dp.emit_shutdown(bot=mock_bot)

    aclose_spy.assert_awaited_once()


def test_settings_redis_pool_and_polling_defaults_and_validators(monkeypatch):
    """验证 Redis 连接池与轮询并发上限配置默认值、环境变量字符串解析、空白回退与严格边界校验。"""
    for key in ("REDIS_MAX_CONNECTIONS", "REDIS_POOL_TIMEOUT", "POLLING_TASKS_CONCURRENCY_LIMIT"):
        monkeypatch.delenv(key, raising=False)

    default_cfg = Settings(_env_file=None)
    assert default_cfg.REDIS_MAX_CONNECTIONS == 50
    assert default_cfg.REDIS_POOL_TIMEOUT == 20.0
    assert default_cfg.POLLING_TASKS_CONCURRENCY_LIMIT == 200

    empty_cfg = Settings(
        _env_file=None,
        REDIS_MAX_CONNECTIONS="",  # type: ignore[arg-type]
        REDIS_POOL_TIMEOUT="   ",  # type: ignore[arg-type]
        POLLING_TASKS_CONCURRENCY_LIMIT="  ",  # type: ignore[arg-type]
    )
    assert empty_cfg.REDIS_MAX_CONNECTIONS == 50
    assert empty_cfg.REDIS_POOL_TIMEOUT == 20.0
    assert empty_cfg.POLLING_TASKS_CONCURRENCY_LIMIT == 200

    str_cfg = Settings(
        _env_file=None,
        REDIS_MAX_CONNECTIONS="64",  # type: ignore[arg-type]
        REDIS_POOL_TIMEOUT="10.5",  # type: ignore[arg-type]
        POLLING_TASKS_CONCURRENCY_LIMIT="32",  # type: ignore[arg-type]
    )
    assert str_cfg.REDIS_MAX_CONNECTIONS == 64
    assert str_cfg.REDIS_POOL_TIMEOUT == 10.5
    assert str_cfg.POLLING_TASKS_CONCURRENCY_LIMIT == 32

    assert Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT="0").POLLING_TASKS_CONCURRENCY_LIMIT is None  # type: ignore[arg-type]
    assert Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT="-5").POLLING_TASKS_CONCURRENCY_LIMIT is None  # type: ignore[arg-type]
    assert Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT=0).POLLING_TASKS_CONCURRENCY_LIMIT is None
    assert Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT=None).POLLING_TASKS_CONCURRENCY_LIMIT is None

    for bad_limit in ("abc", "12.9", 12.9, False, True):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, POLLING_TASKS_CONCURRENCY_LIMIT=bad_limit)  # type: ignore[arg-type]

    for bad_max_conn in (0, 9, "9", "abc"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, REDIS_MAX_CONNECTIONS=bad_max_conn)  # type: ignore[arg-type]

    for bad_timeout in (0, -1, "inf", float("inf"), "nan", "abc"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, REDIS_POOL_TIMEOUT=bad_timeout)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_main_start_polling_passes_tasks_concurrency_limit(fake_redis):
    """验证 main() 启动轮询时向 Dispatcher.start_polling 传入并发任务上限。"""
    import src.main as app_main

    fake_bot = MagicMock()
    fake_dp = MagicMock()
    fake_dp.start_polling = AsyncMock()

    fake_bm = MagicMock()
    fake_bm.load_all = AsyncMock()
    fake_bm.get_all_bots.return_value = [fake_bot]
    fake_bm.setup_all_commands = AsyncMock()
    fake_bm.close_all = AsyncMock()

    fake_ingestion = MagicMock(run=AsyncMock(), stop=MagicMock())
    fake_chunker = MagicMock(run=AsyncMock(), stop=MagicMock())
    fake_embedder = MagicMock(run=AsyncMock(), stop=MagicMock())
    fake_proactive = MagicMock(start=AsyncMock(), stop=MagicMock())

    test_settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="1:tok",
        TELETHON_ENABLED=False,
        POLLING_TASKS_CONCURRENCY_LIMIT=42,
    )

    with (
        patch.object(app_main, "settings", test_settings),
        patch.object(app_main, "check_encryption_key", return_value=None),
        patch.object(app_main, "init_db", AsyncMock()),
        patch.object(app_main, "probe_db_embedding_dimensions", AsyncMock(return_value=1024)),
        patch.object(app_main, "get_redis_client", return_value=fake_redis),
        patch.object(app_main, "bot_manager", fake_bm),
        patch.object(app_main, "StreamIngestionWorker", return_value=fake_ingestion),
        patch.object(app_main, "ChunkerWorker", return_value=fake_chunker),
        patch.object(app_main, "EmbeddingWorker", return_value=fake_embedder),
        patch.object(app_main, "ProactiveWorker", return_value=fake_proactive),
        patch.object(app_main, "create_dispatcher", return_value=fake_dp),
        patch.object(app_main, "close_llm_http_clients", AsyncMock()),
        patch.object(app_main, "close_redis_client", AsyncMock()),
        patch.object(app_main, "close_db_engine", AsyncMock()),
    ):
        await app_main.main()

    fake_dp.start_polling.assert_awaited_once_with(
        fake_bot,
        handle_signals=True,
        close_bot_session=False,
        tasks_concurrency_limit=42,
    )
