import functools
import time
import uuid
from collections.abc import Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram.types import Message

from src.db.redis import get_redis_client


class AgentExecutionGuard:
    """智能体问答执行守卫（分布式锁 + 用户滑动窗口限流）

    采用异步上下文管理器模式，仅在确认触发 Agent 问答后介入：
    1. 群组级单并发分布式锁 (tg:lock:chat:{chat_id})，防止多人同时并发触发 ReAct 推理抢占 Token
    2. 用户级滑动窗口限流 (tg:ratelimit:{chat_id}:{user_id})，默认 60s 内最多 5 次提问
    """

    def __init__(
        self,
        redis_client: aioredis.Redis,
        chat_id: int,
        user_id: int,
        lock_ttl: int = 60,
        rate_limit_count: int = 5,
        rate_limit_window: int = 60,
    ):
        self.redis = redis_client
        self.chat_id = chat_id
        self.user_id = user_id
        self.lock_ttl = lock_ttl
        self.rate_limit_count = rate_limit_count
        self.rate_limit_window = rate_limit_window

        self.lock_key = f"tg:lock:chat:{chat_id}"
        self.lock_token = str(uuid.uuid4())
        self.acquired_lock = False
        self.allowed = False
        self.reject_reason: str | None = None

    async def __aenter__(self):
        # 1. 尝试抢占群组单并发分布式锁 (TTL 60s)
        acquired = await self.redis.set(
            self.lock_key, self.lock_token, ex=self.lock_ttl, nx=True
        )
        if not acquired:
            self.allowed = False
            self.reject_reason = "正在检索思考上一个问题，请稍候..."
            return self

        self.acquired_lock = True

        # 2. 用户滑动窗口限流 (60s 内最多 5 次)
        now_ts = time.time()
        rate_key = f"tg:ratelimit:{self.chat_id}:{self.user_id}"
        pipe = self.redis.pipeline()
        pipe.zremrangebyscore(rate_key, 0, now_ts - self.rate_limit_window)
        pipe.zcard(rate_key)
        pipe.zadd(rate_key, {f"{now_ts}:{self.lock_token}": now_ts})
        pipe.expire(rate_key, self.rate_limit_window + 10)
        res = await pipe.execute()

        current_count = res[1]
        if current_count >= self.rate_limit_count:
            self.allowed = False
            self.reject_reason = f"您提问过于频繁，请稍后再试（每分钟最多 {self.rate_limit_count} 次）。"
            return self

        self.allowed = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # 3. 退出时安全释放分布式锁（仅释放属于当前 token 的锁）
        if self.acquired_lock:
            release_script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            else
                return 0
            end
            """
            try:
                await self.redis.eval(release_script, 1, self.lock_key, self.lock_token)
            except Exception:
                pass


def rate_limit_and_lock(
    lock_ttl: int = 60,
    rate_limit_count: int = 5,
    rate_limit_window: int = 60,
    redis_client: aioredis.Redis | None = None,
) -> Callable:
    """Handler 级单并发分布式锁与滑动窗口防刷装饰器

    使用方法：
        @chat_router.message(BotInvocationFilter())
        @rate_limit_and_lock()
        async def handle_agent_chat(message: Message, ...):
            ...
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            # 1. 自动定位 Message 事件对象
            message: Message | None = None
            for arg in args:
                if isinstance(arg, Message) or (hasattr(arg, "chat") and hasattr(arg, "from_user")):
                    message = arg  # type: ignore
                    break
            if message is None:
                kw_msg = kwargs.get("message")
                if isinstance(kw_msg, Message) or (hasattr(kw_msg, "chat") and hasattr(kw_msg, "from_user")):
                    message = kw_msg  # type: ignore

            if not message or not hasattr(message, "chat"):
                return await func(*args, **kwargs)

            # 2. 获取 Redis 客户端与上下文 ID (优先读取 kwargs 中的 redis_client 依赖注入，其次使用装饰器配置或全局单例)
            client = kwargs.get("redis_client") or redis_client or get_redis_client()
            chat_id = message.chat.id
            user_id = message.from_user.id if message.from_user else 0

            guard = AgentExecutionGuard(
                redis_client=client,
                chat_id=chat_id,
                user_id=user_id,
                lock_ttl=lock_ttl,
                rate_limit_count=rate_limit_count,
                rate_limit_window=rate_limit_window,
            )

            # 3. Fail-Fast 抢锁与限流
            async with guard:
                if not guard.allowed:
                    await message.reply(guard.reject_reason or "请求已被限流，请稍后再试。")
                    return None
                return await func(*args, **kwargs)

        return wrapper

    return decorator
