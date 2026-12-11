import asyncio
import logging
import sys

import litellm

from src.bot.dispatcher import create_dispatcher
from src.bot.manager import bot_manager
from src.bot.middlewares.logging import setup_event_logger
from src.config import find_deprecated_env_vars, settings
from src.db.redis import close_redis_client, get_redis_client
from src.db.session import async_session_factory, close_db_engine, init_db
from src.services.global_config import global_config_store
from src.services.llm_config import check_encryption_key
from src.userbot.listener import TelethonUserbotListener
from src.workers.chunker_worker import ChunkerWorker
from src.workers.ingestion_worker import StreamIngestionWorker
from src.workers.proactive_worker import ProactiveWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
setup_event_logger()
logger = logging.getLogger("memoflow")


async def main() -> None:
    tokens = settings.get_bot_tokens()
    logger.info("Starting Memoflow system...")

    # 启动期检测 .env / 环境中残留的已废弃运行期环境变量并告警（不自动导入）
    deprecated_envs = find_deprecated_env_vars()
    if deprecated_envs:
        logger.warning(
            "检测到 %d 个已废弃的运行期环境变量 (%s)：当前版本已不再从 .env 读取这些项，"
            "请前往超管私聊控制台【⚙️ 全局配置】或群组【📣 主动讨论中心】设置并清理 .env。",
            len(deprecated_envs),
            ", ".join(deprecated_envs),
        )

    # 按群 LLM 的 API Key 加密密钥预检：缺失/非法只告警，不影响正常问答
    enc_key_issue = check_encryption_key()
    if enc_key_issue:
        logger.warning("按群 LLM Key 加密未就绪：%s", enc_key_issue)

    # 1. 确保持久层扩展与表结构就绪，并预热全局运行期配置内存缓存
    try:
        await init_db()
        logger.info("Database schema & extensions verified.")
    except Exception as e:
        logger.warning(
            f"Could not auto-initialize database (run Alembic migrations if in production): {e}"
        )

    try:
        await global_config_store.load(async_session_factory)
    except Exception as e:
        logger.warning("预热全局运行期配置内存缓存失败，将使用内置默认值启动: %s", e)

    redis_client = get_redis_client()

    # 2. 统一初始化并加载所有 Telegram Bot 实例
    await bot_manager.load_all(
        session_factory=async_session_factory,
        fallback_tokens=tokens,
    )
    active_bots = bot_manager.get_all_bots()
    if not active_bots:
        logger.error("No active Telegram bots configured. Please configure .env or DB.")
        sys.exit(1)
    logger.info("Loaded %d active Telegram bots.", len(active_bots))

    # 3. 启动后台 IngestionWorker (快轨入库消费)
    ingestion_worker = StreamIngestionWorker(
        redis_client=redis_client,
        session_factory=async_session_factory,
        stream_key=settings.REDIS_STREAM_KEY,
    )
    ingest_task = asyncio.create_task(ingestion_worker.run())
    logger.info("StreamIngestionWorker background task started.")

    # 4. 启动后台 ChunkerWorker (纯规则分块与单次向量化)
    chunker_worker = ChunkerWorker(
        session_factory=async_session_factory,
    )
    chunker_task = asyncio.create_task(chunker_worker.run())
    logger.info("ChunkerWorker background task started.")

    # 5. 可选启动 Telethon MTProto Userbot 旁路全量监听
    userbot_listener = None
    if settings.TELETHON_ENABLED:
        try:
            userbot_listener = TelethonUserbotListener(
                redis_client=redis_client,
                stream_key=settings.REDIS_STREAM_KEY,
            )
            await userbot_listener.start()
            logger.info("Telethon MTProto Userbot listener started.")
        except Exception as e:
            logger.error(f"Failed to start Telethon Userbot listener: {e}")

    # 6. 初始化 Dispatcher 与 ProactiveWorker
    dp = create_dispatcher(
        session_factory=async_session_factory,
        redis_client=redis_client,
    )
    proactive_worker = ProactiveWorker(
        bot_manager=bot_manager,
        session_factory=async_session_factory,
        redis_client=redis_client,
    )
    proactive_task = asyncio.create_task(proactive_worker.start())
    logger.info("ProactiveWorker background task started.")

    # 7. 自动注册所有 Bot 的 Telegram 快捷命令菜单
    await bot_manager.setup_all_commands()

    try:
        logger.info("Starting aiogram polling loop for %d bots...", len(active_bots))
        await dp.start_polling(
            *active_bots,
            handle_signals=True,
            close_bot_session=False,
            tasks_concurrency_limit=settings.POLLING_TASKS_CONCURRENCY_LIMIT,
        )
    finally:
        logger.info("Initiating graceful shutdown for background workers...")
        ingestion_worker.stop()
        chunker_worker.stop()
        proactive_worker.stop()

        worker_tasks = [ingest_task, chunker_task, proactive_task]
        if userbot_listener:
            try:
                await userbot_listener.stop()
            except Exception as e:
                logger.warning("Error stopping userbot listener: %s", e)

        try:
            await asyncio.wait_for(
                asyncio.gather(*worker_tasks, return_exceptions=True),
                timeout=8.0,
            )
            logger.info("All background workers exited cleanly.")
        except TimeoutError:
            logger.warning("Background workers did not exit in time, cancelling...")
            for t in worker_tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*worker_tasks, return_exceptions=True)

        await bot_manager.close_all()
        await close_redis_client()
        await close_db_engine()
        await litellm.close_litellm_async_clients()
        logger.info("Memoflow gracefully stopped.")


if __name__ == "__main__":
    asyncio.run(main())
