import functools
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram.types import Message

from src.bot.utils.throttler_config import (
    _DAILY_COUNT_RESERVE_SCRIPT,
    _INFLIGHT_RELEASE_SCRIPT,
    _SEM_ACQUIRE_SCRIPT,
    _SEM_RELEASE_SCRIPT,
    _USER_RATE_ALLOW_SCRIPT,
    DEFAULT_DAILY_LIMIT,
    DEFAULT_DAILY_QUESTION_LIMIT,
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_TIMEZONE,
    DEFAULT_USER_RATE_LIMIT_COUNT,
    DEFAULT_USER_RATE_LIMIT_WINDOW,
    SEMAPHORE_TTL_SECONDS,
    _daily_count_key,
    _default_flow_control,
    _extract_chat_flow_control,
    _inflight_key,
    _sem_key,
    _user_rate_key,
)
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory, async_session_factory
from src.i18n import extract_telegram_language_code, resolve_chat_locale, t
from src.services.billing import format_credit_amount, format_limit_amount

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_DAILY_LIMIT",
    "DEFAULT_DAILY_QUESTION_LIMIT",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_TIMEZONE",
    "DEFAULT_USER_RATE_LIMIT_COUNT",
    "DEFAULT_USER_RATE_LIMIT_WINDOW",
    "SEMAPHORE_TTL_SECONDS",
    "AgentExecutionGuard",
    "_daily_count_key",
    "_extract_chat_flow_control",
    "get_flow_control_stats",
    "rate_limit_and_lock",
]


async def _read_daily_used_safe(
    session_factory: SessionFactory | None,
    llm_repo: LLMRepository,
    chat_id: int,
    timezone_str: str,
) -> float:
    """未传 session_factory 时回退全局工厂（与 chat_status 同口径）；DB 不可用时回 0.0"""
    factory = session_factory or async_session_factory
    try:
        async with factory() as session:
            used = await llm_repo.get_daily_quota_used(session, chat_id, timezone_str)
        return float(used) if isinstance(used, (int, float)) else 0.0
    except Exception:
        return 0.0


async def get_flow_control_stats(
    redis_client: aioredis.Redis,
    chat_id: int,
    session_factory: SessionFactory | None = None,
    timezone_str: str = DEFAULT_TIMEZONE,
    llm_repository: LLMRepository = default_llm_repo,
) -> dict[str, Any]:
    """查询群组实时并发信号量占用数、今日已消耗 Credits 及今日已问答次数（供控制台面板展示）。"""
    sem_in_use = 0
    daily_question_count = 0
    try:
        key = _sem_key(chat_id)
        await redis_client.zremrangebyscore(key, 0, time.time())
        sem_in_use = int(await redis_client.zcard(key) or 0)
        count_key, _ttl = _daily_count_key(chat_id, timezone_str)
        raw_count = await redis_client.get(count_key)
        daily_question_count = int(raw_count) if raw_count else 0
    except Exception:
        pass
    daily_used = await _read_daily_used_safe(
        session_factory, llm_repository, chat_id, timezone_str
    )
    return {"sem_in_use": sem_in_use, "daily_used": daily_used, "daily_question_count": daily_question_count}


class AgentExecutionGuard:
    """Agent 问答专属四维流控守卫（仅保护高成本 LLM 问答路径，不干扰普通闲聊摄入）"""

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
        locale: str | None = None,
    ):
        self.redis, self.chat_id, self.user_id, self.lock_ttl = redis_client, chat_id, user_id, lock_ttl
        self.locale = locale
        self.rate_limit_count = max(1, int(rate_limit_count or DEFAULT_USER_RATE_LIMIT_COUNT))
        self.rate_limit_window = max(1, int(rate_limit_window or DEFAULT_USER_RATE_LIMIT_WINDOW))
        self.max_concurrency = max(1, int(max_concurrency or DEFAULT_MAX_CONCURRENCY))
        self.daily_limit = max(0.0, float(daily_limit if daily_limit is not None else DEFAULT_DAILY_LIMIT))
        self.daily_used = max(0.0, float(daily_used or 0.0))
        q_val = daily_question_limit if daily_question_limit is not None else DEFAULT_DAILY_QUESTION_LIMIT
        self.daily_question_limit = max(0, int(q_val))
        self.timezone_str = timezone_str if isinstance(timezone_str, str) and timezone_str else DEFAULT_TIMEZONE
        self.sem_key, self.user_rate_key = _sem_key(chat_id), _user_rate_key(chat_id, user_id)
        self.inflight_key, self.permit_token = _inflight_key(chat_id, user_id), str(uuid.uuid4())
        self.acquired_inflight = self.acquired_permit = self.recorded_user_rate = self.allowed = False
        self._now: float = 0.0
        self.reject_reason: str | None = None

    async def _check_user_guards(self, now: float, member_id: str) -> bool:
        """检查用户级 In-flight 互斥锁与用户滑动窗口频控"""
        if self.user_id <= 0:
            return True
        if not await self.redis.set(self.inflight_key, self.permit_token, ex=self.lock_ttl, nx=True):
            self.reject_reason = t("throttle.inflight", self.locale)
            return False
        self.acquired_inflight = True
        rate_ok = await self.redis.eval(
            _USER_RATE_ALLOW_SCRIPT, 1, self.user_rate_key, now,
            self.rate_limit_window, self.rate_limit_count, member_id,
        )
        if not rate_ok:
            win = (
                t("throttle.window_per_minute", self.locale)
                if self.rate_limit_window == 60
                else t("throttle.window_seconds", self.locale, seconds=self.rate_limit_window)
            )
            self.reject_reason = t(
                "throttle.user_rate_limit",
                self.locale,
                window=win,
                count=self.rate_limit_count,
            )
            return False
        self.recorded_user_rate = True
        return True

    def _check_daily_credits_quota(self) -> bool:
        if self.daily_limit <= 0:
            self.reject_reason = t("throttle.daily_credits_disabled", self.locale)
            return False
        if self.daily_used >= self.daily_limit:
            used_str = format_credit_amount(self.daily_used)
            limit_str = format_limit_amount(self.daily_limit)
            self.reject_reason = t(
                "throttle.daily_credits_exhausted",
                self.locale,
                used=used_str,
                limit=limit_str,
            )
            return False
        return True

    async def _check_daily_question_quota(self) -> bool:
        if self.daily_question_limit <= 0:
            self.reject_reason = t("throttle.daily_questions_disabled", self.locale)
            return False
        if not await self._reserve_daily_question():
            self.reject_reason = t(
                "throttle.daily_questions_exhausted",
                self.locale,
                limit=self.daily_question_limit,
            )
            return False
        return True

    async def __aenter__(self):
        self._now = time.time()
        member_id = f"{self._now}:{self.permit_token}"
        if not await self._check_user_guards(self._now, member_id):
            return self
        acquired_sem = await self.redis.eval(
            _SEM_ACQUIRE_SCRIPT, 1, self.sem_key, self._now,
            self.lock_ttl, self.max_concurrency, self.permit_token,
        )
        if not acquired_sem:
            self.reject_reason = t(
                "throttle.concurrency_exhausted",
                self.locale,
                limit=self.max_concurrency,
            )
            return self
        self.acquired_permit = True
        if not self._check_daily_credits_quota() or not await self._check_daily_question_quota():
            return self
        self.allowed = True
        return self

    async def _reserve_daily_question(self) -> bool:
        """原子预占今日问答次数（放行才计入）；Redis 异常时 fail-open 放行，保底不拖垮可用性。"""
        key, ttl = _daily_count_key(self.chat_id, self.timezone_str)
        try:
            reserved = await self.redis.eval(_DAILY_COUNT_RESERVE_SCRIPT, 1, key, self.daily_question_limit, ttl)
        except Exception:
            logger.warning("每日问答次数计数失败，fail-open 放行 chat_id=%s", self.chat_id, exc_info=True)
            return True
        return bool(reserved)

    async def _safe_eval(self, script: str, key: str, arg: str) -> None:
        try:
            await self.redis.eval(script, 1, key, arg)
        except Exception:
            pass

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        member_id = f"{self._now}:{self.permit_token}"
        if not self.allowed and self.recorded_user_rate:
            try:
                await self.redis.zrem(self.user_rate_key, member_id)
            except Exception:
                pass
        if self.acquired_permit:
            await self._safe_eval(_SEM_RELEASE_SCRIPT, self.sem_key, self.permit_token)
        if self.acquired_inflight:
            await self._safe_eval(_INFLIGHT_RELEASE_SCRIPT, self.inflight_key, self.permit_token)


async def _load_rate_limit_context_with_lang(
    kwargs: dict, chat_id: int
) -> tuple[tuple[int, float, int, int, int, str, float], str | None]:
    """在单次短只读会话内同时获取群流控配置、今日已用限额积分与群语言（fail-open）。"""
    flow_cfg = _default_flow_control()
    session_factory = kwargs.get("session_factory") or async_session_factory
    chat_repo: ChatRepository = kwargs.get("chat_repo") or default_chat_repo
    llm_repository: LLMRepository = kwargs.get("llm_repo") or default_llm_repo
    try:
        async with session_factory() as session:
            chat = await chat_repo.get_chat(session, chat_id)
            flow_cfg = _extract_chat_flow_control(chat)
            chat_lang = getattr(chat, "language", None) if chat else None
            used = await llm_repository.get_daily_quota_used(session, chat_id, flow_cfg[5])
            daily_used = float(used) if isinstance(used, (int, float)) else 0.0
            return (*flow_cfg, daily_used), (chat_lang if isinstance(chat_lang, str) else None)
    except Exception:
        return (*flow_cfg, 0.0), None


async def _load_rate_limit_context(
    kwargs: dict, chat_id: int
) -> tuple[int, float, int, int, int, str, float]:
    """在单次短只读会话内同时获取群流控配置与今日已用限额积分（fail-open）；
    未传 session_factory 时回退全局工厂（与 chat_status 同口径）"""
    ctx, _ = await _load_rate_limit_context_with_lang(kwargs, chat_id)
    return ctx


def _find_message_arg(args: tuple, kwargs: dict) -> Message | None:
    for candidate in (*args, kwargs.get("message")):
        if isinstance(candidate, Message) or (hasattr(candidate, "chat") and hasattr(candidate, "from_user")):
            return candidate  # type: ignore
    return None


async def _build_execution_guard(
    kwargs: dict, redis_client: aioredis.Redis | None, message: Message,
    lock_ttl: int, rate_limit_count: int | None, rate_limit_window: int | None,
) -> AgentExecutionGuard:
    """加载群流控与当日消耗并构建执行守卫"""
    client = kwargs.get("redis_client") or redis_client or get_redis_client()
    user_id = message.from_user.id if message.from_user else 0
    (max_c, daily_limit, cfg_count, cfg_window, question_limit, chat_tz, daily_used), chat_lang = (
        await _load_rate_limit_context_with_lang(kwargs, message.chat.id)
    )
    locale = resolve_chat_locale(
        chat_lang,
        client_language_code=extract_telegram_language_code(message),
    )
    return AgentExecutionGuard(
        redis_client=client, chat_id=message.chat.id, user_id=user_id, lock_ttl=lock_ttl,
        rate_limit_count=rate_limit_count if rate_limit_count is not None else cfg_count,
        rate_limit_window=rate_limit_window if rate_limit_window is not None else cfg_window,
        max_concurrency=max_c, daily_limit=daily_limit, daily_used=daily_used,
        daily_question_limit=question_limit, timezone_str=chat_tz, locale=locale,
    )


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
            guard = await _build_execution_guard(
                kwargs, redis_client, message, lock_ttl, rate_limit_count, rate_limit_window
            )
            async with guard:
                if not guard.allowed:
                    await message.reply(
                        guard.reject_reason or t("throttle.fallback_rejected", guard.locale)
                    )
                    return None
                return await func(*args, **kwargs)

        return wrapper

    return decorator
