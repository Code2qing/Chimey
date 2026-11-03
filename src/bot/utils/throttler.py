import functools
import logging
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis.asyncio as aioredis
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.redis import get_redis_client
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import llm_repo as default_llm_repo
from src.services.billing import (
    DEFAULT_DAILY_CREDITS_LIMIT,
    format_credit_amount,
    format_limit_amount,
)

logger = logging.getLogger(__name__)

# Agent 问答流控默认值（DB 未配置 / 群组无记录 / DB 不可用时的回退）
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_DAILY_LIMIT = DEFAULT_DAILY_CREDITS_LIMIT
DEFAULT_DAILY_QUESTION_LIMIT = 200
DEFAULT_USER_RATE_LIMIT_COUNT = 5
DEFAULT_USER_RATE_LIMIT_WINDOW = 600
DEFAULT_TIMEZONE = "Asia/Shanghai"
# 信号量 permit 与 In-flight 锁共用 TTL：单次问答（多轮迭代 + 推理模型）常超过 60s，
# 60s 会在请求中途过期、保护静默失效；先放宽到 300s 覆盖绝大多数问答，
# 代价是 worker 崩溃未释放时锁最长 5 分钟后才自动回收（fail-open 取舍）。
SEMAPHORE_TTL_SECONDS = 300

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

# Lua: 用户级滑动窗口限流（原子：清过期 → 计数 → 仅放行时计数，被拒不计入）
_USER_RATE_ALLOW_SCRIPT = """
-- tg-user-rate-allow
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - ARGV[2])
local count = redis.call('ZCARD', KEYS[1])
if count < tonumber(ARGV[3]) then
    redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
    redis.call('EXPIRE', KEYS[1], ARGV[2] + 10)
    return 1
end
return 0
"""

# Lua: 每日问答次数预占（原子：INCR → 每次刷新过期 → 超限回滚，被拒不计入）
_DAILY_COUNT_RESERVE_SCRIPT = """
-- tg-daily-count-reserve
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
if count > tonumber(ARGV[1]) then
    redis.call('DECR', KEYS[1])
    return 0
end
return count
"""

# Lua: 用户 In-flight 互斥锁安全释放（仅当 value 匹配自己的 permit_token 时删除）
_INFLIGHT_RELEASE_SCRIPT = """
-- tg-inflight-release
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
else
    return 0
end
"""


def _sem_key(chat_id: int) -> str:
    return f"tg:sem:chat:{chat_id}"


def _user_rate_key(chat_id: int, user_id: int) -> str:
    return f"tg:ratelimit:{chat_id}:{user_id}"


def _inflight_key(chat_id: int, user_id: int) -> str:
    return f"tg:inflight:{chat_id}:{user_id}"


def _daily_count_key(chat_id: int, timezone_str: str) -> tuple[str, int]:
    """按群时区生成今日问答计数 key 与存活秒数（至次日零点 + 1 小时缓冲）。"""
    try:
        tz = ZoneInfo(timezone_str)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    now_local = datetime.now(tz)
    next_midnight = (now_local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    ttl = int((next_midnight - now_local).total_seconds()) + 3600
    return f"tg:dailycount:{chat_id}:{now_local:%Y%m%d}", ttl


async def get_flow_control_stats(
    redis_client: aioredis.Redis,
    chat_id: int,
    session: AsyncSession | None = None,
    timezone_str: str = "Asia/Shanghai",
    llm_repository: Any = None,
) -> dict[str, int | float]:
    """读取群级问答流控实时统计：当前并发占用数、今日 00:00 以来已消耗积分与已用问答次数。"""
    now = time.time()
    sem_key = _sem_key(chat_id)
    await redis_client.zremrangebyscore(sem_key, 0, now)
    sem_in_use = await redis_client.zcard(sem_key) or 0
    daily_used = 0.0
    if session is not None:
        try:
            repo = llm_repository or default_llm_repo
            val = await repo.get_daily_quota_used(session, chat_id, timezone_str)
            if isinstance(val, (int, float)):
                daily_used = float(val)
        except Exception:
            daily_used = 0.0
    daily_question_count = 0
    try:
        count_key, _ttl = _daily_count_key(chat_id, timezone_str)
        raw_count = await redis_client.get(count_key)
        if raw_count is not None:
            daily_question_count = int(raw_count)
    except Exception:
        daily_question_count = 0
    return {
        "sem_in_use": int(sem_in_use),
        "daily_used": daily_used,
        "daily_question_count": daily_question_count,
    }


class AgentExecutionGuard:
    """智能体问答执行守卫（用户级 In-flight 互斥 + 个人滑动窗口 + 群并发信号量 + 群每日积分限额预检 + 每日问答次数保底）"""

    def __init__(
        self,
        redis_client: aioredis.Redis,
        chat_id: int,
        user_id: int,
        lock_ttl: int = SEMAPHORE_TTL_SECONDS,
        rate_limit_count: int = DEFAULT_USER_RATE_LIMIT_COUNT,
        rate_limit_window: int = DEFAULT_USER_RATE_LIMIT_WINDOW,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        daily_limit: float = DEFAULT_DAILY_LIMIT,
        daily_used: float = 0.0,
        daily_question_limit: int = DEFAULT_DAILY_QUESTION_LIMIT,
        timezone_str: str = DEFAULT_TIMEZONE,
    ):
        self.redis = redis_client
        self.chat_id = chat_id
        self.user_id = user_id
        self.lock_ttl = lock_ttl
        self.rate_limit_count = max(
            1, int(rate_limit_count or DEFAULT_USER_RATE_LIMIT_COUNT)
        )
        self.rate_limit_window = max(
            1, int(rate_limit_window or DEFAULT_USER_RATE_LIMIT_WINDOW)
        )
        self.max_concurrency = max(1, int(max_concurrency or DEFAULT_MAX_CONCURRENCY))
        self.daily_limit = max(
            0.0,
            float(daily_limit if daily_limit is not None else DEFAULT_DAILY_LIMIT),
        )
        self.daily_used = max(0.0, float(daily_used or 0.0))
        # 每日问答次数保底：与积分限额同口径，0 = 禁用问答；不限请设大额
        self.daily_question_limit = max(
            0,
            int(
                daily_question_limit
                if daily_question_limit is not None
                else DEFAULT_DAILY_QUESTION_LIMIT
            ),
        )
        self.timezone_str = (
            timezone_str if isinstance(timezone_str, str) and timezone_str else DEFAULT_TIMEZONE
        )

        self.sem_key = _sem_key(chat_id)
        self.user_rate_key = _user_rate_key(chat_id, user_id)
        self.inflight_key = _inflight_key(chat_id, user_id)

        self.permit_token = str(uuid.uuid4())
        self.acquired_inflight = False
        self.acquired_permit = False
        self.recorded_user_rate = False
        self._now: float = 0.0

        self.allowed = False
        self.reject_reason: str | None = None

    async def _check_user_guards(self, now: float, member_id: str) -> bool:
        """检查用户级 In-flight 互斥锁与用户滑动窗口频控"""
        if self.user_id <= 0:
            return True
        acquired_inflight = await self.redis.set(
            self.inflight_key, self.permit_token, ex=self.lock_ttl, nx=True
        )
        if not acquired_inflight:
            self.reject_reason = "您上一个问题还在思考中，请稍候再试。"
            return False
        self.acquired_inflight = True

        rate_ok = await self.redis.eval(
            _USER_RATE_ALLOW_SCRIPT,
            1,
            self.user_rate_key,
            now,
            self.rate_limit_window,
            self.rate_limit_count,
            member_id,
        )
        if not rate_ok:
            if self.rate_limit_window == 60:
                self.reject_reason = (
                    f"您提问过于频繁，请稍后再试（每分钟最多 {self.rate_limit_count} 次）。"
                )
            else:
                self.reject_reason = (
                    f"您提问过于频繁，请稍后再试（{self.rate_limit_window} 秒内最多 {self.rate_limit_count} 次）。"
                )
            return False
        self.recorded_user_rate = True
        return True

    async def __aenter__(self):
        now = time.time()
        self._now = now
        member_id = f"{now}:{self.permit_token}"

        if not await self._check_user_guards(now, member_id):
            self.allowed = False
            return self

        acquired_sem = await self.redis.eval(
            _SEM_ACQUIRE_SCRIPT,
            1,
            self.sem_key,
            now,
            self.lock_ttl,
            self.max_concurrency,
            self.permit_token,
        )
        if not acquired_sem:
            self.allowed = False
            self.reject_reason = (
                f"本群同时进行的问答已达上限（{self.max_concurrency} 个），请稍候再试。"
            )
            return self
        self.acquired_permit = True

        if self.daily_limit <= 0:
            self.allowed = False
            self.reject_reason = "本群今日问答额度已设为 0（已禁用问答）。"
            return self

        if self.daily_used >= self.daily_limit:
            self.allowed = False
            used_str = format_credit_amount(self.daily_used)
            limit_str = format_limit_amount(self.daily_limit)
            self.reject_reason = (
                f"本群今日 Credits 已用尽（已用 {used_str} / {limit_str} Credits，每日 00:00 重置），请明日再试。"
            )
            return self

        if self.daily_question_limit <= 0:
            self.allowed = False
            self.reject_reason = "本群今日问答次数已设为 0（已禁用问答）。"
            return self

        if not await self._reserve_daily_question():
            self.allowed = False
            self.reject_reason = (
                f"本群今日问答次数已达上限（{self.daily_question_limit} 次，每日 00:00 重置），请明日再试。"
            )
            return self

        self.allowed = True
        return self

    async def _reserve_daily_question(self) -> bool:
        """原子预占今日问答次数（放行才计入）；Redis 异常时 fail-open 放行，保底不拖垮可用性。"""
        key, ttl = _daily_count_key(self.chat_id, self.timezone_str)
        try:
            reserved = await self.redis.eval(
                _DAILY_COUNT_RESERVE_SCRIPT,
                1,
                key,
                self.daily_question_limit,
                ttl,
            )
        except Exception:
            logger.warning(
                "每日问答次数计数失败，fail-open 放行 chat_id=%s",
                self.chat_id,
                exc_info=True,
            )
            return True
        return bool(reserved)

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        member_id = f"{self._now}:{self.permit_token}"
        if not self.allowed and self.recorded_user_rate:
            try:
                await self.redis.zrem(self.user_rate_key, member_id)
            except Exception:
                pass
        if self.acquired_permit:
            try:
                await self.redis.eval(
                    _SEM_RELEASE_SCRIPT, 1, self.sem_key, self.permit_token
                )
            except Exception:
                pass
        if self.acquired_inflight:
            try:
                await self.redis.eval(
                    _INFLIGHT_RELEASE_SCRIPT, 1, self.inflight_key, self.permit_token
                )
            except Exception:
                pass


async def _resolve_chat_flow_control(
    kwargs: dict, chat_id: int
) -> tuple[int, float, int, int, int, str]:
    """从 DB 读取群级流控配置（含群时区）；群无记录 / 字段缺失 / DB 不可用时回退默认值（fail-open）。"""
    default_res = (
        DEFAULT_MAX_CONCURRENCY,
        DEFAULT_DAILY_LIMIT,
        DEFAULT_USER_RATE_LIMIT_COUNT,
        DEFAULT_USER_RATE_LIMIT_WINDOW,
        DEFAULT_DAILY_QUESTION_LIMIT,
        DEFAULT_TIMEZONE,
    )
    try:
        session = kwargs.get("session")
        if session is None:
            return default_res
        chat_repo = kwargs.get("chat_repo") or default_chat_repo
        chat = await chat_repo.get_chat(session, chat_id)
        if chat is None:
            return default_res
        max_c = getattr(chat, "agent_max_concurrency", None) or DEFAULT_MAX_CONCURRENCY
        daily = getattr(chat, "agent_daily_limit", None)
        if daily is None or not isinstance(daily, (int, float)):
            daily = DEFAULT_DAILY_LIMIT
        user_count = (
            getattr(chat, "agent_user_rate_limit_count", None)
            or DEFAULT_USER_RATE_LIMIT_COUNT
        )
        user_window = (
            getattr(chat, "agent_user_rate_limit_window", None)
            or DEFAULT_USER_RATE_LIMIT_WINDOW
        )
        question_limit = getattr(chat, "agent_daily_question_limit", None)
        if not isinstance(question_limit, int) or isinstance(question_limit, bool):
            question_limit = DEFAULT_DAILY_QUESTION_LIMIT
        tz = getattr(chat, "timezone", None)
        if not isinstance(tz, str) or not tz:
            tz = DEFAULT_TIMEZONE
        return (
            int(max_c),
            float(daily),
            int(user_count),
            int(user_window),
            int(question_limit),
            tz,
        )
    except Exception:
        return default_res


async def _resolve_daily_used_credits(kwargs: dict, chat_id: int) -> float:
    """从 DB 账本查询本群今日已用限额积分；无 session 或异常时 fail-open 返回 0.0"""
    try:
        session = kwargs.get("session")
        if session is None:
            return 0.0
        chat_repo = kwargs.get("chat_repo") or default_chat_repo
        chat = await chat_repo.get_chat(session, chat_id)
        tz = getattr(chat, "timezone", None) if chat else "Asia/Shanghai"
        if not isinstance(tz, str):
            tz = "Asia/Shanghai"
        llm_repository = kwargs.get("llm_repo") or default_llm_repo
        used = await llm_repository.get_daily_quota_used(session, chat_id, tz)
        return float(used) if isinstance(used, (int, float)) else 0.0
    except Exception:
        return 0.0


def _find_message_arg(args: tuple, kwargs: dict) -> Message | None:
    for arg in args:
        if isinstance(arg, Message) or (
            hasattr(arg, "chat") and hasattr(arg, "from_user")
        ):
            return arg  # type: ignore
    kw_msg = kwargs.get("message")
    if isinstance(kw_msg, Message) or (
        hasattr(kw_msg, "chat") and hasattr(kw_msg, "from_user")
    ):
        return kw_msg  # type: ignore
    return None


def rate_limit_and_lock(
    lock_ttl: int = SEMAPHORE_TTL_SECONDS,
    rate_limit_count: int | None = None,
    rate_limit_window: int | None = None,
    redis_client: aioredis.Redis | None = None,
) -> Callable:
    """Handler 级分布式信号量、个人滑动窗口、每日积分额度预检与每日问答次数保底装饰器"""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            message = _find_message_arg(args, kwargs)
            if not message or not hasattr(message, "chat"):
                return await func(*args, **kwargs)

            client = kwargs.get("redis_client") or redis_client or get_redis_client()
            chat_id = message.chat.id
            user_id = message.from_user.id if message.from_user else 0

            max_c, daily_limit, cfg_count, cfg_window, question_limit, chat_tz = (
                await _resolve_chat_flow_control(kwargs, chat_id)
            )
            daily_used = await _resolve_daily_used_credits(kwargs, chat_id)
            actual_count = (
                rate_limit_count if rate_limit_count is not None else cfg_count
            )
            actual_window = (
                rate_limit_window if rate_limit_window is not None else cfg_window
            )

            guard = AgentExecutionGuard(
                redis_client=client,
                chat_id=chat_id,
                user_id=user_id,
                lock_ttl=lock_ttl,
                rate_limit_count=actual_count,
                rate_limit_window=actual_window,
                max_concurrency=max_c,
                daily_limit=daily_limit,
                daily_used=daily_used,
                daily_question_limit=question_limit,
                timezone_str=chat_tz,
            )

            async with guard:
                if not guard.allowed:
                    await message.reply(
                        guard.reject_reason or "请求已被限流，请稍后再试。"
                    )
                    return None
                return await func(*args, **kwargs)

        return wrapper

    return decorator
