"""统一 LLM 瞬时故障重试策略与异步执行器。"""

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from src.services.llm.errors import LLMError

logger = logging.getLogger("chimey.llm.retry")

DEFAULT_LLM_MAX_RETRIES = 5
DEFAULT_SCORER_MAX_RETRIES = 2
DEFAULT_LIST_MODELS_MAX_RETRIES = 1
DEFAULT_TEST_CONNECTION_MAX_RETRIES = 0

DEFAULT_RETRY_BASE_DELAY = 1.0
DEFAULT_RETRY_MAX_SINGLE_DELAY = 20.0
DEFAULT_RETRY_MAX_TOTAL_WAIT = 45.0
DEFAULT_RETRY_JITTER_RATIO = 0.2
RETRY_AFTER_JITTER_CAP = 0.3


@dataclass(frozen=True, slots=True)
class LLMRetryPolicy:
    """LLM 瞬时错误重试参数配置。"""

    max_retries: int = DEFAULT_LLM_MAX_RETRIES
    base_delay: float = DEFAULT_RETRY_BASE_DELAY
    max_single_delay: float = DEFAULT_RETRY_MAX_SINGLE_DELAY
    max_total_wait: float = DEFAULT_RETRY_MAX_TOTAL_WAIT
    jitter_ratio: float = DEFAULT_RETRY_JITTER_RATIO


NO_RETRY_POLICY = LLMRetryPolicy(max_retries=0)


def build_retry_policy(max_retries: int | None) -> LLMRetryPolicy:
    """按给定重试次数构造标准重试策略（None 回退默认 5 次）。"""
    effective = DEFAULT_LLM_MAX_RETRIES if max_retries is None else max(0, int(max_retries))
    if effective == 0:
        return NO_RETRY_POLICY
    return LLMRetryPolicy(max_retries=effective)


def _compute_retry_after_delay(
    retry_after: float,
    total_waited: float,
    policy: LLMRetryPolicy,
) -> tuple[float | None, str | None]:
    if retry_after > policy.max_single_delay:
        return None, "retry_after_exceeds_single_limit"
    remaining = policy.max_total_wait - total_waited
    if retry_after > remaining:
        return None, "retry_after_exceeds_total_limit"
    jitter = random.uniform(0.0, min(RETRY_AFTER_JITTER_CAP, retry_after * 0.1))
    wait = min(policy.max_single_delay, remaining, retry_after + jitter)
    return wait, None


def _compute_backoff_delay(
    retry_index: int,
    total_waited: float,
    policy: LLMRetryPolicy,
) -> tuple[float | None, str | None]:
    base = min(policy.max_single_delay, policy.base_delay * (2**retry_index))
    jitter = random.uniform(0.0, base * max(0.0, policy.jitter_ratio))
    wait = min(policy.max_single_delay, base + jitter)
    if total_waited + wait > policy.max_total_wait:
        return None, "total_wait_exceeded"
    return wait, None


def compute_retry_delay(
    exc: LLMError,
    retry_index: int,
    total_waited: float,
    policy: LLMRetryPolicy,
) -> tuple[float | None, str | None]:
    """决定本次失败后应等待的秒数；不可重试或超限时返回 (None, abort_reason)。"""
    if not exc.retryable:
        return None, "non_retryable"
    if retry_index >= policy.max_retries:
        return None, "max_retries_exceeded"
    if exc.retry_after is not None and exc.retry_after > 0:
        return _compute_retry_after_delay(exc.retry_after, total_waited, policy)
    return _compute_backoff_delay(retry_index, total_waited, policy)


def _should_log_abort(attempt: int, abort_reason: str | None) -> bool:
    if attempt > 0:
        return True
    return abort_reason in (
        "retry_after_exceeds_single_limit",
        "retry_after_exceeds_total_limit",
        "total_wait_exceeded",
    )


async def execute_with_llm_retry[T](
    operation: Callable[[], Awaitable[T]],
    *,
    policy: LLMRetryPolicy | None,
    protocol: str,
    model: str = "",
    operation_name: str = "complete",
) -> T:
    """在统一 LLM 异常语义之上执行带指数退避与 Retry-After 保护的异步重试。"""
    active_policy = policy if policy is not None else NO_RETRY_POLICY
    total_waited = 0.0
    attempt = 0

    while True:
        try:
            return await operation()
        except LLMError as exc:
            delay, abort_reason = compute_retry_delay(exc, attempt, total_waited, active_policy)
            if delay is None:
                if _should_log_abort(attempt, abort_reason):
                    logger.warning(
                        "[LLMRetry] 停止重试 protocol=%s op=%s model=%s attempts=%d/%d "
                        "reason=%s err=%s status=%s code=%s waited=%.2fs",
                        protocol,
                        operation_name,
                        model or "-",
                        attempt + 1,
                        active_policy.max_retries + 1,
                        abort_reason,
                        type(exc).__name__,
                        exc.status_code,
                        exc.error_code or exc.error_type or "-",
                        total_waited,
                    )
                raise

            attempt += 1
            logger.warning(
                "[LLMRetry] protocol=%s op=%s model=%s 第 %d/%d 次重试 "
                "(err=%s, status=%s, code=%s, retry_after=%s, sleep=%.2fs)",
                protocol,
                operation_name,
                model or "-",
                attempt,
                active_policy.max_retries,
                type(exc).__name__,
                exc.status_code,
                exc.error_code or exc.error_type or "-",
                f"{exc.retry_after:.2f}s" if exc.retry_after is not None else "-",
                delay,
            )
            await asyncio.sleep(delay)
            total_waited += delay
