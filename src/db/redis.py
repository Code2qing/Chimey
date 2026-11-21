
import redis.asyncio as aioredis

from src.config import settings

_redis_client: aioredis.Redis | None = None


def create_redis_client() -> aioredis.Redis:
    """创建一个新的 Redis 异步客户端（非单例，调用方负责关闭）

    使用 BlockingConnectionPool：当服务重启恢复积压或多 Bot 并发突发超过连接池上限时，
    等待已建连的短连接释放后复用，避免默认 ConnectionPool 直接抛出 MaxConnectionsError。
    """
    pool = aioredis.BlockingConnectionPool.from_url(
        settings.REDIS_URL,
        max_connections=settings.REDIS_MAX_CONNECTIONS,
        timeout=settings.REDIS_POOL_TIMEOUT,
        encoding="utf-8",
        decode_responses=False,
    )
    return aioredis.Redis.from_pool(pool)


def get_redis_client() -> aioredis.Redis:
    """获取 Redis 异步客户端单例"""
    global _redis_client
    if _redis_client is None:
        _redis_client = create_redis_client()
    return _redis_client


async def close_redis_client() -> None:
    """关闭 Redis 连接池"""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
