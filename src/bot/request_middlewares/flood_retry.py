"""Telegram Bot API 429 (Flood Control / RetryAfter) 请求级退避重试中间件。"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import GetUpdates, SendChatAction, TelegramMethod
from aiogram.methods.base import Response, TelegramType

logger = logging.getLogger("memoflow.telegram.flood_retry")

DEFAULT_MAX_RETRIES = 3
DEFAULT_MAX_RETRY_AFTER = 30.0
DEFAULT_MAX_TOTAL_WAIT = 45.0
DEFAULT_SAFETY_BUFFER = 0.5
DEFAULT_MAX_JITTER = 0.3
_COOLDOWN_PRUNE_THRESHOLD = 256

DEFAULT_SKIP_METHODS: tuple[type[TelegramMethod[Any]], ...] = (
    GetUpdates,
    SendChatAction,
)


class TelegramFloodRetryMiddleware(BaseRequestMiddleware):
    """捕获 Telegram 429 (TelegramRetryAfter) 并按 (bot_id, chat_id) 共享冷却窗口退避重试。

    设计约束：
    - 跳过 GetUpdates（轮询自有退避）与 SendChatAction（状态提示独立配额桶，由 typing.py 自行处理）；
    - 严格遵守 Telegram 返回的 retry_after，叠加安全缓冲与微小抖动，防整秒边界与并发同时唤醒撞车；
    - 对单次 retry_after、总等待时长与最大重试次数均设硬上限，避免长时限流挂死协程或久占并发锁；
    - 冷却窗口仅在当前中间件管理的方法间按 (bot_id, chat_id) 共享，不与 chat_action 互相污染。
    """

    def __init__(
        self,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_retry_after: float = DEFAULT_MAX_RETRY_AFTER,
        max_total_wait: float = DEFAULT_MAX_TOTAL_WAIT,
        safety_buffer: float = DEFAULT_SAFETY_BUFFER,
        max_jitter: float = DEFAULT_MAX_JITTER,
        skip_methods: tuple[type[TelegramMethod[Any]], ...] = DEFAULT_SKIP_METHODS,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.max_retries = max(0, int(max_retries))
        self.max_retry_after = max(0.0, float(max_retry_after))
        self.max_total_wait = max(0.0, float(max_total_wait))
        self.safety_buffer = max(0.0, float(safety_buffer))
        self.max_jitter = max(0.0, float(max_jitter))
        self.skip_methods = tuple(skip_methods)
        self._clock = clock
        self._sleeper = sleeper
        self._jitter_fn = jitter_fn
        self._cooldown_until: dict[tuple[int, str], float] = {}

    @staticmethod
    def _resolve_bot_id(bot: Bot) -> int:
        bot_id = getattr(bot, "id", None)
        if isinstance(bot_id, int) and not isinstance(bot_id, bool):
            return bot_id
        return id(bot)

    @classmethod
    def _build_cooldown_key(cls, bot: Bot, method: TelegramMethod[Any]) -> tuple[int, str] | None:
        chat_id = getattr(method, "chat_id", None)
        if chat_id is None:
            return None
        return (cls._resolve_bot_id(bot), str(chat_id))

    def _prune_expired_cooldowns(self, now: float) -> None:
        if len(self._cooldown_until) <= _COOLDOWN_PRUNE_THRESHOLD:
            return
        expired = [k for k, deadline in self._cooldown_until.items() if deadline <= now]
        for k in expired:
            self._cooldown_until.pop(k, None)

    def _record_cooldown(self, key: tuple[int, str] | None, wait_baseline: float) -> None:
        if key is None or wait_baseline <= 0:
            return
        now = self._clock()
        self._prune_expired_cooldowns(now)
        deadline = now + wait_baseline
        prev = self._cooldown_until.get(key, 0.0)
        if deadline > prev:
            self._cooldown_until[key] = deadline

    def _sample_jitter(self) -> float:
        if self.max_jitter <= 0:
            return 0.0
        return max(0.0, float(self._jitter_fn(0.0, self.max_jitter)))

    async def _wait_for_active_cooldown(
        self,
        key: tuple[int, str] | None,
        method: TelegramMethod[Any],
        total_wait: float,
    ) -> float:
        """若同 (bot_id, chat_id) 正在冷却窗口内，先等待窗口结束再发出请求。"""
        if key is None:
            return total_wait

        max_cooldown_remaining = self.max_retry_after + self.safety_buffer
        while True:
            deadline = self._cooldown_until.get(key)
            if deadline is None:
                return total_wait
            now = self._clock()
            remaining = deadline - now
            if remaining <= 0:
                self._cooldown_until.pop(key, None)
                return total_wait

            jitter = self._sample_jitter()
            wait_seconds = remaining + jitter
            if remaining > max_cooldown_remaining or total_wait + wait_seconds > self.max_total_wait:
                retry_secs = max(1, math.ceil(remaining))
                logger.warning(
                    "[TelegramFloodRetry] %s 命中活跃冷却窗口但超出等待预算，直接放弃 "
                    "(bot=%s, chat=%s, remaining=%.2fs, waited=%.2fs)",
                    type(method).__name__,
                    key[0],
                    key[1],
                    remaining,
                    total_wait,
                )
                raise TelegramRetryAfter(
                    method=method,
                    message=f"Too Many Requests: active flood cooldown ({retry_secs}s)",
                    retry_after=retry_secs,
                )

            logger.warning(
                "[TelegramFloodRetry] %s 命中同群冷却窗口，等待 %.2fs 后发送 (bot=%s, chat=%s)",
                type(method).__name__,
                wait_seconds,
                key[0],
                key[1],
            )
            await self._sleeper(wait_seconds)
            total_wait += wait_seconds

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        if isinstance(method, self.skip_methods):
            return await make_request(bot, method)

        key = self._build_cooldown_key(bot, method)
        chat_id = key[1] if key is not None else None
        bot_id = key[0] if key is not None else self._resolve_bot_id(bot)
        total_wait = 0.0
        retries = 0

        while True:
            total_wait = await self._wait_for_active_cooldown(key, method, total_wait)
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                raw_retry_after = max(0.0, float(exc.retry_after))
                baseline = raw_retry_after + self.safety_buffer
                # 即使本次放弃重试，也记录冷却基线，避免同群并发请求继续撞墙延长惩罚
                self._record_cooldown(key, baseline)

                reason: str | None = None
                wait_seconds = baseline + self._sample_jitter()
                if retries >= self.max_retries:
                    reason = "max_retries_exceeded"
                elif raw_retry_after > self.max_retry_after:
                    reason = "retry_after_exceeds_limit"
                elif total_wait + wait_seconds > self.max_total_wait:
                    reason = "total_wait_budget_exceeded"

                if reason is not None:
                    logger.warning(
                        "[TelegramFloodRetry] %s 429 限流放弃重试 "
                        "(bot=%s, chat=%s, retry_after=%ss, retries=%d/%d, waited=%.2fs, reason=%s)",
                        type(method).__name__,
                        bot_id,
                        chat_id,
                        exc.retry_after,
                        retries,
                        self.max_retries,
                        total_wait,
                        reason,
                    )
                    raise

                retries += 1
                logger.warning(
                    "[TelegramFloodRetry] %s 触发 429 限流 (bot=%s, chat=%s, retry_after=%ss)，"
                    "等待 %.2fs 后进行第 %d/%d 次重试",
                    type(method).__name__,
                    bot_id,
                    chat_id,
                    exc.retry_after,
                    wait_seconds,
                    retries,
                    self.max_retries,
                )
                await self._sleeper(wait_seconds)
                total_wait += wait_seconds
