"""MCP OAuth 应用内全局滑动窗口限流与流式请求体大小限制中间件。"""

from __future__ import annotations

import json
import math
import time
from collections import deque
from collections.abc import Callable, Mapping

from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from src.mcp.oauth_constants import (
    CONSENT_MAX_FORM_BODY_BYTES,
    OAUTH_PROTOCOL_MAX_BODY_BYTES,
    OAUTH_RATE_LIMIT_AUTHORIZE,
    OAUTH_RATE_LIMIT_CONSENT,
    OAUTH_RATE_LIMIT_REGISTER,
    OAUTH_RATE_LIMIT_TOKEN,
)

DEFAULT_OAUTH_RATE_LIMITS: dict[str, tuple[int, int]] = {
    "register": OAUTH_RATE_LIMIT_REGISTER,
    "authorize": OAUTH_RATE_LIMIT_AUTHORIZE,
    "consent": OAUTH_RATE_LIMIT_CONSENT,
    "token": OAUTH_RATE_LIMIT_TOKEN,
}


def _classify_oauth_endpoint(path: str, method: str) -> tuple[str | None, int | None]:
    """按路径与方法返回 (限流桶名称, 流式请求体字节上限)。"""
    norm = path.rstrip("/") or "/"
    if norm == "/register":
        return "register", OAUTH_PROTOCOL_MAX_BODY_BYTES if method == "POST" else None
    if norm == "/authorize":
        return "authorize", OAUTH_PROTOCOL_MAX_BODY_BYTES if method == "POST" else None
    if norm == "/oauth" or norm.startswith("/oauth/"):
        return "consent", CONSENT_MAX_FORM_BODY_BYTES if method == "POST" else None
    if norm in ("/token", "/revoke"):
        return "token", OAUTH_PROTOCOL_MAX_BODY_BYTES if method == "POST" else None
    return None, None


class _SlidingWindowLimiter:
    """进程内轻量全局滑动窗口限流器（按桶固定上限内存，无 IP 字典泄漏风险）。"""

    def __init__(
        self,
        limits: Mapping[str, tuple[int, int]],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits = dict(limits)
        self._clock = clock
        self._windows: dict[str, deque[float]] = {name: deque() for name in self._limits}

    def check_and_record(self, bucket: str) -> int:
        """检查是否放行；放行返回 0，超限返回建议重试秒数（>= 1）。"""
        spec = self._limits.get(bucket)
        if spec is None:
            return 0
        max_requests, window_seconds = spec
        if max_requests <= 0 or window_seconds <= 0:
            return 0
        now = self._clock()
        cutoff = now - window_seconds
        dq = self._windows[bucket]
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= max_requests:
            retry_after = max(1, math.ceil(dq[0] + window_seconds - now))
            return retry_after
        dq.append(now)
        return 0


async def _send_rate_limited(send: Send, *, retry_after: int, send_body: bool = True) -> None:
    payload = json.dumps(
        {
            "error": "rate_limit_exceeded",
            "error_description": f"Too many requests. Retry after {retry_after} seconds.",
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"retry-after", str(retry_after).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload if send_body else b""})


class OAuthProtectionMiddleware:
    """为 OAuth 公开端点提供应用内全局限流与流式请求体字节上限（防 chunked 大包打爆内存）。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        rate_limits: Mapping[str, tuple[int, int]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._app = app
        self._limiter = _SlidingWindowLimiter(
            rate_limits if rate_limits is not None else DEFAULT_OAUTH_RATE_LIMITS,
            clock=clock,
        )
        self._consent_body_limited_app = RequestBodyLimitMiddleware(app, CONSENT_MAX_FORM_BODY_BYTES)
        self._protocol_body_limited_app = RequestBodyLimitMiddleware(
            app, OAUTH_PROTOCOL_MAX_BODY_BYTES
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        method = (scope.get("method") or "").upper()
        if method == "OPTIONS":
            await self._app(scope, receive, send)
            return

        bucket, max_body_bytes = _classify_oauth_endpoint(scope.get("path") or "/", method)
        if bucket is not None:
            retry_after = self._limiter.check_and_record(bucket)
            if retry_after > 0:
                await _send_rate_limited(
                    send, retry_after=retry_after, send_body=(method != "HEAD")
                )
                return

        if max_body_bytes == CONSENT_MAX_FORM_BODY_BYTES:
            await self._consent_body_limited_app(scope, receive, send)
            return
        if max_body_bytes == OAUTH_PROTOCOL_MAX_BODY_BYTES:
            await self._protocol_body_limited_app(scope, receive, send)
            return
        await self._app(scope, receive, send)
