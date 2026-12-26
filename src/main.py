from __future__ import annotations

import asyncio
import logging
import sys
from typing import TYPE_CHECKING, Any

from src.bot.dispatcher import create_dispatcher
from src.bot.manager import bot_manager
from src.bot.middlewares.logging import setup_event_logger
from src.config import find_deprecated_env_vars, settings
from src.db.redis import close_redis_client, get_redis_client
from src.db.session import (
    async_session_factory,
    close_db_engine,
    init_db,
    probe_db_embedding_dimensions,
)
from src.mcp import MCPConfigError, MCPServerConfig, MCPServerRunner, MCPToolContext
from src.services.global_config import global_config_store
from src.services.llm import close_llm_http_clients
from src.services.llm_config import check_encryption_key
from src.workers.chunker_worker import ChunkerWorker
from src.workers.embedding_worker import EmbeddingWorker
from src.workers.ingestion_worker import StreamIngestionWorker
from src.workers.proactive_worker import ProactiveWorker
from src.workers.report_worker import ReportWorker
from src.workers.user_memory_worker import UserMemoryWorker

if TYPE_CHECKING:
    from src.userbot.listener import TelethonUserbotListener

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
setup_event_logger()
logger = logging.getLogger("chimey")


async def _prepare_infrastructure() -> None:
    """启动预检：告警废弃环境变量与加密密钥，初始化 DB 扩展、探测向量维度并预热全局配置。"""
    deprecated_envs = find_deprecated_env_vars()
    if deprecated_envs:
        logger.warning(
            "检测到 %d 个已废弃的运行期环境变量 (%s)：当前版本已不再从 .env 读取这些项，"
            "请前往超管私聊控制台【⚙️ 全局配置】或群组【📣 主动讨论中心】设置并清理 .env。",
            len(deprecated_envs),
            ", ".join(deprecated_envs),
        )
    enc_key_issue = check_encryption_key()
    if enc_key_issue:
        logger.warning("按群 LLM Key 加密未就绪：%s", enc_key_issue)

    try:
        await init_db()
        db_dim = await probe_db_embedding_dimensions()
        logger.info("Database schema & extensions verified (embedding vector dim=%d).", db_dim)
    except Exception as e:
        logger.warning(
            "Could not auto-initialize database (run Alembic migrations if in production): %s", e
        )

    try:
        await global_config_store.load(async_session_factory)
    except Exception as e:
        logger.warning("预热全局运行期配置内存缓存失败，将使用内置默认值启动: %s", e)


async def _start_background_services(
    redis_client: Any,
) -> tuple[list[Any], list[asyncio.Task[Any]], TelethonUserbotListener | None]:
    """拉起所有常驻后台 Worker 及可选 Telethon Userbot 监听器。"""
    workers: list[Any] = []
    tasks: list[asyncio.Task[Any]] = []
    if settings.MCP_ENABLED:
        mcp_cfg = MCPServerConfig.from_settings(settings)
        mcp_ctx = MCPToolContext(
            session_factory=async_session_factory,
            allowed_chat_ids=mcp_cfg.allowed_chat_ids,
        )
        mcp_runner = MCPServerRunner(mcp_cfg, mcp_ctx)
        mcp_task = await mcp_runner.start_and_wait_ready()
        workers.append(mcp_runner)
        tasks.append(mcp_task)

    ingestion_worker = StreamIngestionWorker(
        redis_client=redis_client,
        session_factory=async_session_factory,
        stream_key=settings.REDIS_STREAM_KEY,
    )
    chunker_worker = ChunkerWorker(session_factory=async_session_factory)
    embedding_worker = EmbeddingWorker(session_factory=async_session_factory)
    proactive_worker = ProactiveWorker(
        bot_manager=bot_manager,
        session_factory=async_session_factory,
        redis_client=redis_client,
    )
    user_memory_worker = UserMemoryWorker(session_factory=async_session_factory)
    report_worker = ReportWorker(
        bot_manager=bot_manager,
        session_factory=async_session_factory,
        redis_client=redis_client,
    )

    workers.extend(
        [
            ingestion_worker,
            chunker_worker,
            embedding_worker,
            proactive_worker,
            user_memory_worker,
            report_worker,
        ]
    )
    tasks.extend(
        [
            asyncio.create_task(ingestion_worker.run()),
            asyncio.create_task(chunker_worker.run()),
            asyncio.create_task(embedding_worker.run()),
            asyncio.create_task(proactive_worker.start()),
            asyncio.create_task(user_memory_worker.run()),
            asyncio.create_task(report_worker.run()),
        ]
    )
    logger.info(
        "All background workers started (Ingestion / Chunker / Embedding / Proactive / UserMemory / Report)."
    )

    userbot_listener = None
    if settings.TELETHON_ENABLED:
        try:
            from src.userbot.listener import TelethonUserbotListener

            userbot_listener = TelethonUserbotListener(
                redis_client=redis_client,
                stream_key=settings.REDIS_STREAM_KEY,
            )
            await userbot_listener.start()
            logger.info("Telethon MTProto Userbot listener started.")
        except Exception as e:
            logger.error("Failed to start Telethon Userbot listener: %s", e)

    return workers, tasks, userbot_listener


async def _shutdown_services(
    workers: list[Any],
    worker_tasks: list[asyncio.Task[Any]],
    userbot_listener: TelethonUserbotListener | None,
) -> None:
    """优雅停止全部后台 Worker、Bot 实例与底层连接池。"""
    logger.info("Initiating graceful shutdown for background workers...")
    for worker in workers:
        worker.stop()
    if userbot_listener:
        try:
            await userbot_listener.stop()
        except Exception as e:
            logger.warning("Error stopping userbot listener: %s", e)

    try:
        await asyncio.wait_for(asyncio.gather(*worker_tasks, return_exceptions=True), timeout=8.0)
        logger.info("All background workers exited cleanly.")
    except TimeoutError:
        logger.warning("Background workers did not exit in time, cancelling...")
        for t in worker_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)

    await bot_manager.close_all()
    await close_llm_http_clients()
    await close_redis_client()
    await close_db_engine()
    logger.info("Chimey gracefully stopped.")


async def main() -> None:
    if settings.MCP_ENABLED:
        try:
            from src.mcp import validate_mcp_server_config

            validate_mcp_server_config(MCPServerConfig.from_settings(settings))
        except MCPConfigError as exc:
            logger.error("MCP Server 启动预检失败：%s", exc)
            sys.exit(1)

    tokens = settings.get_bot_tokens()
    logger.info("Starting Chimey system...")
    await _prepare_infrastructure()

    redis_client = get_redis_client()
    await bot_manager.load_all(tokens)
    active_bots = bot_manager.get_all_bots()
    if not active_bots:
        logger.error(
            "No valid Telegram bots loaded. Please configure TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKENS in .env."
        )
        sys.exit(1)
    logger.info("Loaded %d active Telegram bots.", len(active_bots))

    dp = create_dispatcher(session_factory=async_session_factory, redis_client=redis_client)
    workers: list[Any] = []
    worker_tasks: list[asyncio.Task[Any]] = []
    userbot_listener: TelethonUserbotListener | None = None

    try:
        workers, worker_tasks, userbot_listener = await _start_background_services(redis_client)
        await bot_manager.setup_all_commands()
        logger.info("Starting aiogram polling loop for %d bots...", len(active_bots))
        await dp.start_polling(
            *active_bots,
            handle_signals=True,
            close_bot_session=False,
            tasks_concurrency_limit=settings.POLLING_TASKS_CONCURRENCY_LIMIT,
        )
    finally:
        await _shutdown_services(workers, worker_tasks, userbot_listener)


if __name__ == "__main__":
    asyncio.run(main())
