"""MCP Server 独立启动入口（`python -m src.mcp`）。

适用于不启动 Telegram Bot 轮询与后台 Worker 的独立部署或本地调试场景。
注意：
- 独立进程仅在启动时预热一次 `global_config_store`；若后续在 Telegram 超管面板修改了
  Embedding/Rerank 配置，需重启本独立进程以同步最新配置；
- 若开启了 `MCP_OAUTH_ENABLED=true`，数据库账号需具备 `mcp_oauth_*` 表的读写权限。
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

import uvicorn

from src.config import settings
from src.db.session import (
    async_session_factory,
    close_db_engine,
    init_db,
    probe_db_embedding_dimensions,
)
from src.mcp.auth import MCPConfigError
from src.mcp.server import ManagedUvicornServer, MCPServerConfig, create_mcp_http_app
from src.mcp.tools import MCPToolContext
from src.services.global_config import global_config_store
from src.services.llm import close_llm_http_clients
from src.services.llm_config import check_encryption_key

logger = logging.getLogger("chimey.mcp")


async def _prepare_standalone_runtime(*, oauth_enabled: bool = False) -> None:
    """独立模式预热：验证密钥、DB 扩展/向量维度与全局运行期配置。"""
    enc_issue = check_encryption_key()
    if enc_issue:
        logger.warning("加密密钥未就绪，全局配置中的敏感凭据可能无法解密：%s", enc_issue)

    try:
        await init_db()
    except Exception as exc:
        if oauth_enabled:
            logger.warning(
                "MCP OAuth 独立模式自动建表失败（请确保已执行 alembic upgrade head 且账号对 mcp_oauth_* 表有写权限）: %s",
                exc,
            )
        else:
            logger.warning("Could not auto-initialize database in MCP standalone mode: %s", exc)

    try:
        db_dim = await probe_db_embedding_dimensions()
        logger.info("MCP standalone DB verified (embedding vector dim=%d).", db_dim)
    except Exception as exc:
        logger.warning("Failed to probe database embedding dimensions in MCP standalone mode: %s", exc)

    try:
        await global_config_store.load(async_session_factory)
    except Exception as exc:
        logger.warning("预热全局运行期配置失败，将使用内置默认值：%s", exc)


def _install_standalone_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    server: ManagedUvicornServer,
) -> list[signal.Signals]:
    """在事件循环上注册 SIGINT/SIGTERM 触发柔和停机，确保 finally 清理必定执行。"""
    registered: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, setattr, server, "should_exit", True)
            registered.append(sig)
        except (NotImplementedError, RuntimeError):
            continue
    return registered


async def run_standalone(config: MCPServerConfig | None = None) -> None:
    """以独立进程运行无状态 Streamable HTTP MCP Server。"""
    resolved_cfg = config or MCPServerConfig.from_settings(settings)
    ctx = MCPToolContext(
        session_factory=async_session_factory,
        allowed_chat_ids=resolved_cfg.allowed_chat_ids,
    )
    app = create_mcp_http_app(resolved_cfg, ctx)
    await _prepare_standalone_runtime(oauth_enabled=resolved_cfg.oauth_enabled)

    uv_cfg = uvicorn.Config(
        app=app,
        host=resolved_cfg.host,
        port=resolved_cfg.port,
        log_level="info",
        access_log=True,
        timeout_graceful_shutdown=resolved_cfg.graceful_shutdown_timeout,
    )
    server = ManagedUvicornServer(uv_cfg)
    loop = asyncio.get_running_loop()
    registered_sigs = _install_standalone_signal_handlers(loop, server)

    auth_mode = "OAuth 2.1 (Telegram OTP)" if resolved_cfg.oauth_enabled else "Bearer Token"
    logger.info(
        "Starting standalone MCP Streamable HTTP server on http://%s:%d%s (health=%s, auth=%s). "
        "Note: restart this process after updating Embedding/Rerank settings in admin panel.",
        resolved_cfg.host,
        resolved_cfg.port,
        resolved_cfg.path,
        resolved_cfg.health_path,
        auth_mode,
    )
    try:
        await server.serve()
    finally:
        for sig in registered_sigs:
            loop.remove_signal_handler(sig)
        await close_llm_http_clients()
        await close_db_engine()
        logger.info("Standalone MCP server gracefully stopped.")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        asyncio.run(run_standalone())
    except MCPConfigError as exc:
        logger.error("MCP Server 启动预检失败：%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
