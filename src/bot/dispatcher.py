import redis.asyncio as aioredis
from aiogram import Dispatcher
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage

from src.bot.handlers.admin import admin_router
from src.bot.handlers.chat import chat_router
from src.bot.handlers.group_memory import group_memory_router
from src.bot.handlers.persona import persona_router
from src.bot.handlers.report import report_router
from src.bot.handlers.user_memory import user_memory_router
from src.bot.middlewares.ingestion import RedisStreamIngestionMiddleware
from src.bot.middlewares.logging import UpdateLoggingMiddleware, setup_event_logger
from src.config import settings
from src.db.redis import create_redis_client, get_redis_client
from src.db.session import SessionFactory, async_session_factory


def create_dispatcher(
    session_factory: SessionFactory = async_session_factory,
    redis_client: aioredis.Redis | None = None,
    storage: BaseStorage | None = None,
) -> Dispatcher:
    """构建并装配 aiogram 调度器、中间件与路由链"""
    if redis_client is None:
        redis_client = get_redis_client()

    # 安装 aiogram.event 日志增强拦截器
    setup_event_logger()

    if storage is None:
        if isinstance(redis_client, aioredis.Redis):
            # FSM storage 必须用独立 client：aiogram 在停机时（Dispatcher.__init__
            # 注册的 self.shutdown -> self.fsm.close）会 close storage 的 redis，
            # 若与 worker 共享单例，会把 worker 在途的 xreadgroup BLOCK 读一起掐断
            # （读到 EOF -> ConnectionError: Connection closed by server）。
            # 独立 client 的关闭完全归 aiogram 所有，worker 的单例不受影响。
            storage = RedisStorage(
                redis=create_redis_client(),
                state_ttl=60 * 60 * 24,
            )
        else:
            storage = MemoryStorage()

    dp = Dispatcher(storage=storage)
    dp["redis_client"] = redis_client
    dp["session_factory"] = session_factory

    # 0. 全局 Update 上下文追踪中间件：赋能日志输出更丰富的 chat_id, user_id 及事件预览
    dp.update.outer_middleware(UpdateLoggingMiddleware())

    # 1. 消息持续快轨摄入中间件：拦截所有群聊消息推入 Redis Stream
    dp.message.outer_middleware(
        RedisStreamIngestionMiddleware(
            redis_client=redis_client,
            stream_key=settings.REDIS_STREAM_KEY,
            session_factory=session_factory,
        )
    )

    # 2. 装配业务路由器（并发锁与限流已下沉至 Agent 问答专属 Guard 守卫，零误伤普通闲聊）
    dp.include_router(admin_router)
    dp.include_router(persona_router)
    dp.include_router(user_memory_router)
    dp.include_router(group_memory_router)
    dp.include_router(report_router)
    dp.include_router(chat_router)

    return dp
