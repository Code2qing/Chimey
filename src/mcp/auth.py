"""MCP Server Bearer Token ASGI 鉴权中间件。"""

from __future__ import annotations

import hmac
import json
from collections.abc import Iterable

from starlette.types import ASGIApp, Receive, Scope, Send


class MCPConfigError(ValueError):
    """MCP Server 启动配置不合法时抛出的快速失败异常。"""


def validate_mcp_auth_token(token: str | None) -> str:
    """校验 MCP Bearer Token 非空，防止未鉴权暴露群聊记录。"""
    cleaned = (token or "").strip()
    if not cleaned:
        raise MCPConfigError(
            "MCP_AUTH_TOKEN 不能为空：启用 MCP Server 时必须配置非空 Bearer Token，以防群聊记录未鉴权暴露。"
        )
    return cleaned


def _extract_bearer_token(scope: Scope) -> bytes | None:
    """从 ASGI HTTP 请求头中提取 Authorization: Bearer <token>（UTF-8 编码，不区分 scheme 大小写）。"""
    for raw_name, raw_value in scope.get("headers") or ():
        if raw_name.lower() != b"authorization":
            continue
        try:
            header_val = raw_value.decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        parts = header_val.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1].strip()
            return token.encode("utf-8") if token else None
        return None
    return None


async def _send_unauthorized(send: Send, *, send_body: bool = True) -> None:
    """返回标准 401 JSON 响应与 WWW-Authenticate: Bearer 响应头（HEAD 请求不发送响应体）。"""
    body = json.dumps({"error": "Unauthorized"}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b"Bearer"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body if send_body else b""})


class BearerTokenAuthMiddleware:
    """基于静态 Bearer Token 的轻量 ASGI 鉴权中间件（仅放行 lifespan 与健康探针路径）。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        auth_token: str,
        exempt_paths: Iterable[str] = ("/healthz",),
    ) -> None:
        self.app = app
        self._expected_token_bytes = validate_mcp_auth_token(auth_token).encode("utf-8")
        self._exempt_paths = frozenset(p.rstrip("/") or "/" for p in exempt_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        if scope["type"] != "http":
            return

        path = (scope.get("path") or "/").rstrip("/") or "/"
        method = (scope.get("method") or "").upper()
        if path in self._exempt_paths and method in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return

        provided = _extract_bearer_token(scope)
        if not provided or not hmac.compare_digest(provided, self._expected_token_bytes):
            await _send_unauthorized(send, send_body=(method != "HEAD"))
            return

        await self.app(scope, receive, send)
