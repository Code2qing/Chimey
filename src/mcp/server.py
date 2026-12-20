"""MCP Streamable HTTP Server 装配与内嵌/独立生命周期管理。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from collections.abc import Generator
from dataclasses import dataclass

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp

from src.config import Settings, settings
from src.mcp.auth import BearerTokenAuthMiddleware, MCPConfigError, validate_mcp_auth_token
from src.mcp.tools import MCPToolContext, register_chat_tools

logger = logging.getLogger("chimey.mcp")

_DEFAULT_GRACEFUL_SHUTDOWN_TIMEOUT = 5

_SERVER_INSTRUCTIONS = (
    "Chimey 群聊记录只读查询服务。调用任何按群检索工具前，请先调用 list_chats 获取目标群组的 "
    "chat_id、timezone、current_time 与 latest_message_time，再使用 search_chat_history、"
    "get_message_context、count_messages_or_events 或 search_episodic_memory 精准查询。"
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

    def __post_init__(self) -> None:
        norm_path = _normalize_http_path(self.path, default="/mcp")
        norm_health = _normalize_http_path(self.health_path, default="/healthz")
        if norm_path == norm_health:
            raise MCPConfigError(
                f"MCP_PATH ({norm_path}) 不能与健康检查路径 ({norm_health}) 相同。"
            )
        object.__setattr__(self, "path", norm_path)
        object.__setattr__(self, "health_path", norm_health)

    @classmethod
    def from_settings(cls, cfg: Settings = settings) -> MCPServerConfig:
        return cls(
            host=cfg.MCP_HOST,
            port=cfg.MCP_PORT,
            path=cfg.MCP_PATH,
            auth_token=cfg.MCP_AUTH_TOKEN,
            allowed_chat_ids=cfg.get_mcp_allowed_chat_ids(),
        )


def create_mcp_server(
    ctx: MCPToolContext | None = None,
    *,
    health_path: str = "/healthz",
) -> MCPServer:
    """创建并注册全部只读聊天工具的 MCPServer 实例。"""
    tool_ctx = ctx or MCPToolContext()
    norm_health = _normalize_http_path(health_path, default="/healthz")
    server = MCPServer(
        name="chimey-chat-history",
        instructions=_SERVER_INSTRUCTIONS,
        log_level="INFO",
    )
    register_chat_tools(server, tool_ctx)

    @server.custom_route(norm_health, methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return server


def create_mcp_http_app(
    config: MCPServerConfig,
    ctx: MCPToolContext | None = None,
) -> ASGIApp:
    """构建无状态 Streamable HTTP ASGI 应用，外层包裹静态 Bearer Token 鉴权中间件。"""
    token = validate_mcp_auth_token(config.auth_token)
    tool_ctx = ctx or MCPToolContext(allowed_chat_ids=config.allowed_chat_ids)
    mcp_server = create_mcp_server(tool_ctx, health_path=config.health_path)

    # 反向代理/隧道场景会传递自定义 Host 头；接口已强制静态 Bearer Token 鉴权，
    # 关闭 DNS Rebinding Host 拦截以避免 421 Misdirected Request。
    transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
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
        # 禁用 uvicorn 0.58+ 默认的信号劫持与退出重放，统一交由宿主事件循环管理停机
        yield

    def install_signal_handlers(self) -> None:
        # 兼容旧版 uvicorn 钩子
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
    ) -> None:
        self.config = config
        self._app = create_mcp_http_app(config, ctx)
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
        logger.info(
            "Starting embedded MCP Streamable HTTP server on http://%s:%d%s (health=%s)",
            self.config.host,
            self.config.port,
            self.config.path,
            self.config.health_path,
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
