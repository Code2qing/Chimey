
import redis.asyncio as aioredis

from src.config import settings

_redis_client: aioredis.Redis | None = None


def create_redis_client() -> aioredis.Redis:
    """创建一个新的 Redis 异步客户端（非单例，调用方负责关闭）"""
    return aioredis.from_url(
        settings.REDIS_URL,
        encoding="utf-8",
        decode_responses=False,
    )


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
