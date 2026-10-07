import functools
import time
import uuid
from collections.abc import Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram.types import Message

from src.db.redis import get_redis_client
from src.db.repositories import chat_repo as default_chat_repo

# Agent 问答流控默认值（DB 未配置 / 群组无记录 / DB 不可用时的回退）
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_DAILY_LIMIT = 60
# 群级 24h 滑动窗口长度（秒）
DAILY_LIMIT_WINDOW_SECONDS = 24 * 3600
# 信号量 permit TTL（秒）：worker 崩溃未释放时自动回收
SEMAPHORE_TTL_SECONDS = 60

# Lua: 信号量占用（原子：清过期 permit → 计数 → 未满则占用）
_SEM_ACQUIRE_SCRIPT = """
-- tg-sem-acquire
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
local count = redis.call('ZCARD', KEYS[1])
if count < tonumber(ARGV[3]) then
    redis.call('ZADD', KEYS[1], ARGV[1] + ARGV[2], ARGV[4])
    redis.call('PEXPIRE', KEYS[1], ARGV[2] * 1000)
    return 1
end
return 0
"""

# Lua: 信号量释放
_SEM_RELEASE_SCRIPT = """
-- tg-sem-release
return redis.call('ZREM', KEYS[1], ARGV[1])
"""

# Lua: 群级 24h 滑动窗口限流（原子：清过期 → 计数 → 仅放行时计数）
_DAILY_ALLOW_SCRIPT = """
-- tg-daily-allow
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - ARGV[2])
local count = redis.call('ZCARD', KEYS[1])
if count < tonumber(ARGV[3]) then
    redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
    redis.call('EXPIRE', KEYS[1], ARGV[2] + 60)
    return 1
end
return 0
"""


def _sem_key(chat_id: int) -> str:
    return f"tg:sem:chat:{chat_id}"


def _daily_key(chat_id: int) -> str:
    return f"tg:ratelimit:daily:{chat_id}"


async def get_flow_control_stats(
    redis_client: aioredis.Redis, chat_id: int
) -> dict[str, int]:
    """读取群级问答流控实时统计：当前并发占用数、过去 24h 已放行问答次数。

    读取前先清理过期条目，保证计数准确；仅用于管理面板展示。
    """
    now = time.time()
    sem_key = _sem_key(chat_id)
    daily_key = _daily_key(chat_id)
    await redis_client.zremrangebyscore(sem_key, 0, now)
    sem_in_use = await redis_client.zcard(sem_key) or 0
    await redis_client.zremrangebyscore(daily_key, 0, now - DAILY_LIMIT_WINDOW_SECONDS)
    daily_used = await redis_client.zcard(daily_key) or 0
    return {"sem_in_use": int(sem_in_use), "daily_used": int(daily_used)}


class AgentExecutionGuard:
    """智能体问答执行守卫（分布式信号量 + 双层滑动窗口限流）

    采用异步上下文管理器模式，仅在确认触发 Agent 问答后介入：
    1. 群组级分布式信号量 (tg:sem:chat:{chat_id})：ZSET + Lua 原子占用，
       并发数按群可配（默认 2），permit 60s TTL 自愈，worker 崩溃不死锁
    2. 用户级滑动窗口限流 (tg:ratelimit:{chat_id}:{user_id})，默认 60s 内最多 5 次提问
    3. 群组级 24h 滑动窗口限流 (tg:ratelimit:daily:{chat_id})，默认 24h 内最多 60 次
    """

    def __init__(
        self,
        redis_client: aioredis.Redis,
        chat_id: int,
        user_id: int,
        lock_ttl: int = SEMAPHORE_TTL_SECONDS,
        rate_limit_count: int = 5,
        rate_limit_window: int = 60,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        daily_limit: int = DEFAULT_DAILY_LIMIT,
    ):
        self.redis = redis_client
        self.chat_id = chat_id
        self.user_id = user_id
        self.lock_ttl = lock_ttl
        self.rate_limit_count = rate_limit_count
        self.rate_limit_window = rate_limit_window
        # 防御性钳制：并发数至少为 1，避免误配置导致全群问答死锁
        self.max_concurrency = max(1, int(max_concurrency or DEFAULT_MAX_CONCURRENCY))
        self.daily_limit = max(0, int(daily_limit if daily_limit is not None else DEFAULT_DAILY_LIMIT))

        self.sem_key = _sem_key(chat_id)
        self.permit_token = str(uuid.uuid4())
        self.acquired_permit = False
        self.daily_key = _daily_key(chat_id)
        self.allowed = False
        self.reject_reason: str | None = None

    async def __aenter__(self):
        now = time.time()

        # 1. 占用群组信号量 permit
        acquired = await self.redis.eval(
            _SEM_ACQUIRE_SCRIPT,
            1,
            self.sem_key,
            now,
            self.lock_ttl,
            self.max_concurrency,
            self.permit_token,
        )
        if not acquired:
            self.allowed = False
            self.reject_reason = (
                f"本群同时进行的问答已达上限（{self.max_concurrency} 个），请稍候再试。"
            )
            return self

        self.acquired_permit = True

        # 2. 用户滑动窗口限流 (60s 内最多 N 次)
        rate_key = f"tg:ratelimit:{self.chat_id}:{self.user_id}"
        pipe = self.redis.pipeline()
        pipe.zremrangebyscore(rate_key, 0, now - self.rate_limit_window)
        pipe.zcard(rate_key)
        pipe.zadd(rate_key, {f"{now}:{self.permit_token}": now})
        pipe.expire(rate_key, self.rate_limit_window + 10)
        res = await pipe.execute()

        current_count = res[1]
        if current_count >= self.rate_limit_count:
            self.allowed = False
            self.reject_reason = f"您提问过于频繁，请稍后再试（每分钟最多 {self.rate_limit_count} 次）。"
            return self

        # 3. 群组 24h 滑动窗口限流（仅放行时计数）
        daily_ok = await self.redis.eval(
            _DAILY_ALLOW_SCRIPT,
            1,
            self.daily_key,
            now,
            DAILY_LIMIT_WINDOW_SECONDS,
            self.daily_limit,
            f"{now}:{self.permit_token}",
        )
        if not daily_ok:
            self.allowed = False
            self.reject_reason = (
                f"本群 24 小时内问答次数已达上限（{self.daily_limit} 次），请稍后再试。"
            )
            return self

        self.allowed = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        # 退出时释放信号量 permit（Lua 原子删除自己的 token）
        if self.acquired_permit:
            try:
                await self.redis.eval(_SEM_RELEASE_SCRIPT, 1, self.sem_key, self.permit_token)
            except Exception:
                pass


async def _resolve_chat_flow_control(kwargs: dict, chat_id: int) -> tuple[int, int]:
    """从 DB 读取群级流控配置；群无记录 / 字段缺失 / DB 不可用时回退默认值（fail-open）。

    注意：aiogram DI 并不注入 chat_repo（dispatcher 只注入 session），
    因此沿用全仓库惯例 `chat_repo or default_chat_repo`，否则按群配置永远读不到。
    """
    try:
        session = kwargs.get("session")
        if session is None:
            return DEFAULT_MAX_CONCURRENCY, DEFAULT_DAILY_LIMIT
        chat_repo = kwargs.get("chat_repo") or default_chat_repo
        chat = await chat_repo.get_chat(session, chat_id)
        if chat is None:
            return DEFAULT_MAX_CONCURRENCY, DEFAULT_DAILY_LIMIT
        max_c = getattr(chat, "agent_max_concurrency", None) or DEFAULT_MAX_CONCURRENCY
        daily = getattr(chat, "agent_daily_limit", None)
        if daily is None:
            daily = DEFAULT_DAILY_LIMIT
        return int(max_c), int(daily)
    except Exception:
        return DEFAULT_MAX_CONCURRENCY, DEFAULT_DAILY_LIMIT


def rate_limit_and_lock(
    lock_ttl: int = SEMAPHORE_TTL_SECONDS,
    rate_limit_count: int = 5,
    rate_limit_window: int = 60,
    redis_client: aioredis.Redis | None = None,
) -> Callable:
    """Handler 级分布式信号量与滑动窗口防刷装饰器

    使用方法：
        @chat_router.message(BotInvocationFilter())
        @rate_limit_and_lock()
        async def handle_agent_chat(message: Message, ...):
            ...

    群级并发数 / 24h 上限从 DB 群配置读取（无配置时回退默认值）；
    用户级 60s 滑动窗口仍由装饰器参数控制。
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

            # 3. 读取群级流控配置（DB，fail-open 回退默认值）
            max_concurrency, daily_limit = await _resolve_chat_flow_control(kwargs, chat_id)

            guard = AgentExecutionGuard(
                redis_client=client,
                chat_id=chat_id,
                user_id=user_id,
                lock_ttl=lock_ttl,
                rate_limit_count=rate_limit_count,
                rate_limit_window=rate_limit_window,
                max_concurrency=max_concurrency,
                daily_limit=daily_limit,
            )

            # 4. Fail-Fast 抢信号量与限流
            async with guard:
                if not guard.allowed:
                    await message.reply(guard.reject_reason or "请求已被限流，请稍后再试。")
                    return None
                return await func(*args, **kwargs)

        return wrapper

    return decorator
