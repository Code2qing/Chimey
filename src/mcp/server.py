"""MCP Streamable HTTP Server 装配与内嵌/独立生命周期管理。"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import logging
import socket
from collections.abc import Generator, Mapping
from dataclasses import dataclass

import uvicorn
from mcp.server.auth.routes import create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from src.config import Settings, settings
from src.db.repositories.mcp_oauth import MCPOAuthRepository, mcp_oauth_repo
from src.mcp.auth import (
    BearerTokenAuthMiddleware,
    MCPConfigError,
    resolve_oauth_telegram_user_id,
    validate_mcp_auth_token,
    validate_mcp_public_url,
)
from src.mcp.oauth_constants import (
    DEFAULT_ACCESS_TOKEN_TTL_SECONDS,
    DEFAULT_REFRESH_TOKEN_TTL_SECONDS,
    MCP_OAUTH_SCOPES,
    OAUTH_RESERVED_PATHS,
    OAUTH_RESERVED_PREFIXES,
)
from src.mcp.oauth_provider import MCPOAuthProvider
from src.mcp.oauth_ratelimit import OAuthProtectionMiddleware
from src.mcp.oauth_telegram import OTPNotifier, TelegramOTPNotifier
from src.mcp.oauth_ui import register_oauth_ui_routes
from src.mcp.tools import MCPToolContext, register_chat_tools
from src.utils.crypto import SecretKeyConfigError, encrypt_secret

logger = logging.getLogger("chimey.mcp")

_DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT = 5
_SERVER_NAME = "chimey-chat-history"
_SERVER_TITLE = "Chimey"
_SERVER_DESCRIPTION = "Read-only retrieval service for Chimey Telegram group chat history and episodic memory"

_SERVER_INSTRUCTIONS = (
    "Chimey read-only group chat memory service. Before calling any per-group retrieval tool, "
    "call list_chats first to obtain the target group's chat_id, timezone, current_time, and "
    "latest_message_time, then use search_chat_history, get_message_context, "
    "count_messages_or_events, or search_episodic_memory for targeted queries."
)


def _normalize_http_path(raw_path: str, *, default: str) -> str:
    cleaned = (raw_path or "").strip()
    if not cleaned:
        return default
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    return cleaned.rstrip("/") or "/"


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """MCP HTTP 服务启动参数快照。"""

    host: str = "0.0.0.0"
    port: int = 8000
    path: str = "/mcp"
    auth_token: str | None = None
    allowed_chat_ids: frozenset[int] | None = None
    health_path: str = "/healthz"
    graceful_shutdown_timeout: int = _DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT
    oauth_enabled: bool = False
    public_url: str | None = None
    oauth_telegram_user_id: int | None = None
    oauth_access_token_ttl_seconds: int = DEFAULT_ACCESS_TOKEN_TTL_SECONDS
    oauth_refresh_token_ttl_seconds: int = DEFAULT_REFRESH_TOKEN_TTL_SECONDS
    telegram_bot_tokens: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        norm_path = _normalize_http_path(self.path, default="/mcp")
        norm_health = _normalize_http_path(self.health_path, default="/healthz")
        if norm_path == norm_health:
            raise MCPConfigError(
                f"MCP_PATH ({norm_path}) 不能与健康检查路径 ({norm_health}) 相同。"
            )
        if self.oauth_enabled:
            if norm_path in OAUTH_RESERVED_PATHS or norm_path.startswith(OAUTH_RESERVED_PREFIXES):
                raise MCPConfigError(f"MCP_PATH ({norm_path}) 与 OAuth 保留路由冲突。")
            if norm_health in OAUTH_RESERVED_PATHS or norm_health.startswith(
                OAUTH_RESERVED_PREFIXES
            ):
                raise MCPConfigError(f"健康检查路径 ({norm_health}) 与 OAuth 保留路由冲突。")
            if self.oauth_access_token_ttl_seconds <= 0 or self.oauth_refresh_token_ttl_seconds <= 0:
                raise MCPConfigError("OAuth Token 有效期必须为正整数秒。")
            if self.oauth_refresh_token_ttl_seconds < self.oauth_access_token_ttl_seconds:
                raise MCPConfigError(
                    "MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS 不能小于 MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS。"
                )
        object.__setattr__(self, "path", norm_path)
        object.__setattr__(self, "health_path", norm_health)

    @classmethod
    def from_settings(cls, cfg: Settings = settings) -> MCPServerConfig:
        oauth_user_id = (
            resolve_oauth_telegram_user_id(
                cfg.MCP_OAUTH_TELEGRAM_USER_ID,
                cfg.SUPER_ADMIN_IDS if isinstance(cfg.SUPER_ADMIN_IDS, list) else (),
            )
            if cfg.MCP_OAUTH_ENABLED
            else cfg.MCP_OAUTH_TELEGRAM_USER_ID
        )
        return cls(
            host=cfg.MCP_HOST,
            port=cfg.MCP_PORT,
            path=cfg.MCP_PATH,
            auth_token=cfg.MCP_AUTH_TOKEN,
            allowed_chat_ids=cfg.get_mcp_allowed_chat_ids(),
            oauth_enabled=cfg.MCP_OAUTH_ENABLED,
            public_url=cfg.MCP_PUBLIC_URL,
            oauth_telegram_user_id=oauth_user_id,
            oauth_access_token_ttl_seconds=cfg.MCP_OAUTH_ACCESS_TOKEN_TTL_SECONDS,
            oauth_refresh_token_ttl_seconds=cfg.MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS,
            telegram_bot_tokens=tuple(cfg.get_bot_tokens()),
        )


def validate_mcp_server_config(
    config: MCPServerConfig,
    *,
    has_custom_notifier: bool = False,
) -> tuple[str | None, int | None]:
    """统一启动预检：静态模式校验 Bearer Token，OAuth 模式校验公网地址、接收者与 Bot 凭据。"""
    if not config.oauth_enabled:
        validate_mcp_auth_token(config.auth_token)
        return None, None

    public_url = validate_mcp_public_url(config.public_url)
    owner_uid = resolve_oauth_telegram_user_id(config.oauth_telegram_user_id)
    if not has_custom_notifier and not config.telegram_bot_tokens:
        raise MCPConfigError(
            "启用 MCP OAuth 时必须配置 TELEGRAM_BOT_TOKEN（或 TELEGRAM_BOT_TOKENS），用于发送一次性验证码。"
        )
    try:
        encrypt_secret("mcp-oauth-startup-check")
    except SecretKeyConfigError as exc:
        raise MCPConfigError(
            f"启用 MCP OAuth 时必须配置合法的 LLM_CONFIG_ENCRYPTION_KEY（用于加密客户端密钥与 OTP Pepper）：{exc}"
        ) from exc
    return public_url, owner_uid


def _build_oauth_components(
    config: MCPServerConfig,
    tool_ctx: MCPToolContext,
    *,
    public_url: str,
    owner_user_id: int,
    otp_notifier: OTPNotifier | None,
    oauth_repo: MCPOAuthRepository,
) -> tuple[AuthSettings, MCPOAuthProvider]:
    resource_server_url = public_url if config.path == "/" else f"{public_url}{config.path}"
    auth_settings = AuthSettings.model_validate(
        {
            "issuer_url": public_url,
            "resource_server_url": resource_server_url,
            "client_registration_options": ClientRegistrationOptions(
                enabled=True,
                valid_scopes=list(MCP_OAUTH_SCOPES),
                default_scopes=list(MCP_OAUTH_SCOPES),
            ),
            "revocation_options": RevocationOptions(enabled=True),
            "required_scopes": list(MCP_OAUTH_SCOPES),
            "scopes_supported": list(MCP_OAUTH_SCOPES),
            "validate_token_resource": True,
        }
    )
    notifier = otp_notifier or TelegramOTPNotifier(bot_tokens=config.telegram_bot_tokens)
    provider = MCPOAuthProvider(
        session_factory=tool_ctx.session_factory,
        issuer_url=public_url,
        resource_server_url=resource_server_url,
        owner_telegram_user_id=owner_user_id,
        notifier=notifier,
        static_auth_token=config.auth_token,
        access_token_ttl_seconds=config.oauth_access_token_ttl_seconds,
        refresh_token_ttl_seconds=config.oauth_refresh_token_ttl_seconds,
        scopes=MCP_OAUTH_SCOPES,
        repo=oauth_repo,
    )
    return auth_settings, provider


def _get_server_version() -> str:
    try:
        return importlib.metadata.version("chimey")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _attach_protected_resource_name(
    starlette_app: Starlette,
    *,
    auth_settings: AuthSettings,
    resource_name: str,
) -> None:
    """为 SDK 生成的 RFC 9728 受保护资源元数据路由补齐标准 resource_name 字段。"""
    if auth_settings.resource_server_url is None:
        return
    scopes = (
        auth_settings.required_scopes
        if auth_settings.scopes_supported is None
        else auth_settings.scopes_supported
    )
    replacement_routes = create_protected_resource_routes(
        resource_url=auth_settings.resource_server_url,
        authorization_servers=[auth_settings.issuer_url],
        scopes_supported=scopes,
        resource_name=resource_name,
    )
    if not replacement_routes:
        return
    target_path = replacement_routes[0].path
    starlette_app.router.routes[:] = [
        replacement_routes[0] if getattr(route, "path", None) == target_path else route
        for route in starlette_app.router.routes
    ]


def create_mcp_server(
    ctx: MCPToolContext | None = None,
    *,
    health_path: str = "/healthz",
    auth: AuthSettings | None = None,
    auth_server_provider: MCPOAuthProvider | None = None,
) -> MCPServer:
    """创建并注册全部只读聊天工具的 MCPServer 实例。"""
    tool_ctx = ctx or MCPToolContext()
    norm_health = _normalize_http_path(health_path, default="/healthz")
    server = MCPServer(
        name=_SERVER_NAME,
        title=_SERVER_TITLE,
        description=_SERVER_DESCRIPTION,
        version=_get_server_version(),
        instructions=_SERVER_INSTRUCTIONS,
        log_level="INFO",
        auth=auth,
        auth_server_provider=auth_server_provider,
    )
    register_chat_tools(server, tool_ctx)

    @server.custom_route(norm_health, methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return server


def create_mcp_http_app(
    config: MCPServerConfig,
    ctx: MCPToolContext | None = None,
    *,
    otp_notifier: OTPNotifier | None = None,
    oauth_repo: MCPOAuthRepository = mcp_oauth_repo,
    oauth_rate_limits: Mapping[str, tuple[int, int]] | None = None,
) -> ASGIApp:
    """构建无状态 Streamable HTTP ASGI 应用（支持静态 Bearer Token 或单人 Telegram OTP OAuth 2.1）。"""
    public_url, owner_uid = validate_mcp_server_config(
        config,
        has_custom_notifier=otp_notifier is not None,
    )
    tool_ctx = ctx or MCPToolContext(allowed_chat_ids=config.allowed_chat_ids)

    # 反向代理/隧道场景会传递自定义 Host 头；接口已强制鉴权，
    # 关闭 DNS Rebinding Host 拦截以避免 421 Misdirected Request。
    transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    if config.oauth_enabled:
        if public_url is None or owner_uid is None:
            raise MCPConfigError("OAuth 公开地址或验证码接收用户 ID 未完成初始化校验。")
        auth_settings, provider = _build_oauth_components(
            config,
            tool_ctx,
            public_url=public_url,
            owner_user_id=owner_uid,
            otp_notifier=otp_notifier,
            oauth_repo=oauth_repo,
        )
        mcp_server = create_mcp_server(
            tool_ctx,
            health_path=config.health_path,
            auth=auth_settings,
            auth_server_provider=provider,
        )
        register_oauth_ui_routes(
            mcp_server,
            provider,
            secure_cookie=public_url.startswith("https://"),
        )
        starlette_app = mcp_server.streamable_http_app(
            streamable_http_path=config.path,
            json_response=True,
            stateless_http=True,
            transport_security=transport_security,
            host=config.host,
        )
        _attach_protected_resource_name(
            starlette_app,
            auth_settings=auth_settings,
            resource_name=_SERVER_TITLE,
        )
        return OAuthProtectionMiddleware(starlette_app, rate_limits=oauth_rate_limits)

    token = validate_mcp_auth_token(config.auth_token)
    mcp_server = create_mcp_server(tool_ctx, health_path=config.health_path)
    starlette_app = mcp_server.streamable_http_app(
        streamable_http_path=config.path,
        json_response=True,
        stateless_http=True,
        transport_security=transport_security,
        host=config.host,
    )
    return BearerTokenAuthMiddleware(
        starlette_app,
        auth_token=token,
        exempt_paths=(config.health_path,),
    )


class ManagedUvicornServer(uvicorn.Server):
    """受控 uvicorn：不劫持/重放进程信号，并提供启动就绪事件通知。"""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready_event: asyncio.Event = asyncio.Event()

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield

    def install_signal_handlers(self) -> None:
        return

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started:
            self.ready_event.set()


class MCPServerRunner:
    """管理内嵌 MCP HTTP Server 的启动就绪校验、后台运行与优雅停机。"""

    def __init__(
        self,
        config: MCPServerConfig,
        ctx: MCPToolContext | None = None,
        *,
        otp_notifier: OTPNotifier | None = None,
    ) -> None:
        self.config = config
        self._app = create_mcp_http_app(config, ctx, otp_notifier=otp_notifier)
        uv_cfg = uvicorn.Config(
            app=self._app,
            host=config.host,
            port=config.port,
            log_level="info",
            access_log=True,
            timeout_graceful_shutdown=config.graceful_shutdown_timeout,
        )
        self._server = ManagedUvicornServer(uv_cfg)

    async def run(self) -> None:
        auth_mode = "OAuth 2.1 (Telegram OTP)" if self.config.oauth_enabled else "Bearer Token"
        logger.info(
            "Starting embedded MCP Streamable HTTP server on http://%s:%d%s (health=%s, auth=%s)",
            self.config.host,
            self.config.port,
            self.config.path,
            self.config.health_path,
            auth_mode,
        )
        try:
            await self._server.serve()
        except SystemExit as exc:
            raise RuntimeError(
                f"MCP Server 启动失败（退出码 {exc.code}），请检查监听地址 "
                f"{self.config.host}:{self.config.port} 是否被占用或不可绑定。"
            ) from exc

    async def start_and_wait_ready(self, timeout: float = 10.0) -> asyncio.Task[None]:
        """后台启动服务并等待端口绑定与 lifespan 就绪；启动失败时立即向上抛错。"""
        task: asyncio.Task[None] = asyncio.create_task(self.run())
        ready_waiter = asyncio.create_task(self._server.ready_event.wait())
        try:
            done, _ = await asyncio.wait(
                {task, ready_waiter},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not ready_waiter.done():
                ready_waiter.cancel()

        if task in done:
            exc = task.exception()
            if exc is not None:
                raise exc
            raise RuntimeError("MCP Server 在完成就绪前异常退出。")

        if ready_waiter not in done:
            self.stop()
            task.cancel()
            raise TimeoutError(
                f"MCP Server 在 {timeout:.1f}s 内未能完成启动就绪（{self.config.host}:{self.config.port}）。"
            )
        return task

    def stop(self) -> None:
        self._server.should_exit = True
