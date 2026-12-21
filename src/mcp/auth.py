"""MCP Server Bearer Token ASGI 鉴权中间件。"""

from __future__ import annotations

import hmac
import json
from collections.abc import Iterable, Sequence

from pydantic import AnyHttpUrl, ValidationError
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


def validate_mcp_public_url(public_url: str | None) -> str:
    """校验 OAuth 公开基地址（要求 HTTPS 或本机回环 HTTP，且不含路径、查询串与锚点）。"""
    cleaned = (public_url or "").strip().rstrip("/")
    if not cleaned:
        raise MCPConfigError(
            "MCP_PUBLIC_URL 不能为空：启用 MCP OAuth 时必须配置公网 HTTPS 基地址（例如 https://mcp.example.com）。"
        )
    try:
        parsed = AnyHttpUrl(cleaned)
    except ValidationError as exc:
        raise MCPConfigError(f"MCP_PUBLIC_URL 格式非法（{cleaned!r}）：{exc}") from exc

    if parsed.scheme != "https" and parsed.host not in ("localhost", "127.0.0.1", "[::1]"):
        raise MCPConfigError(
            f"MCP_PUBLIC_URL 必须使用 https://（仅本机调试允许 localhost/127.0.0.1）：{cleaned!r}"
        )
    if parsed.username or parsed.password:
        raise MCPConfigError("MCP_PUBLIC_URL 不能包含用户名或密码凭据。")
    if parsed.query or parsed.fragment:
        raise MCPConfigError(f"MCP_PUBLIC_URL 不能包含查询参数或锚点：{cleaned!r}")
    if parsed.path and parsed.path != "/":
        raise MCPConfigError(
            f"MCP_PUBLIC_URL 只需填写域名根地址（例如 https://mcp.example.com），不要附加路径 {parsed.path!r}。"
        )
    return str(parsed).rstrip("/")


def resolve_oauth_telegram_user_id(
    explicit_user_id: int | None,
    super_admin_ids: Sequence[int] = (),
) -> int:
    """解析单人 OAuth Telegram 一次性验证码接收者（显式指定优先，否则唯一超管自动回退）。"""
    if explicit_user_id is not None:
        if explicit_user_id <= 0:
            raise MCPConfigError("MCP_OAUTH_TELEGRAM_USER_ID 必须是正整数 Telegram 用户 ID。")
        return explicit_user_id

    unique_admins = tuple(dict.fromkeys(int(uid) for uid in super_admin_ids if int(uid) > 0))
    if len(unique_admins) == 1:
        return unique_admins[0]
    if not unique_admins:
        raise MCPConfigError(
            "启用 MCP OAuth 时必须配置 MCP_OAUTH_TELEGRAM_USER_ID（或在 SUPER_ADMIN_IDS 中配置唯一超管 ID）以接收一次性验证码。"
        )
    raise MCPConfigError(
        "检测到多个 SUPER_ADMIN_IDS，为避免验证码发送给错误账号，请显式配置 MCP_OAUTH_TELEGRAM_USER_ID。"
    )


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
