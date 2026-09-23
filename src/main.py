import asyncio
import logging
import signal
import sys

import litellm
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from src.bot.commands import setup_bot_commands
from src.bot.dispatcher import create_dispatcher
from src.bot.middlewares.logging import setup_event_logger
from src.config import settings
from src.db.redis import close_redis_client, get_redis_client
from src.db.session import async_session_factory, init_db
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
    if not settings.TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Please configure .env file.")
        sys.exit(1)

    logger.info("Starting Memoflow system...")

    # 1. 确保持久层扩展与表结构就绪
    try:
        await init_db()
        logger.info("Database schema & extensions verified.")
    except Exception as e:
        logger.warning(f"Could not auto-initialize database (run Alembic migrations if in production): {e}")

    redis_client = get_redis_client()

    # 2. 启动后台 IngestionWorker (快轨入库消费)
    ingestion_worker = StreamIngestionWorker(
        redis_client=redis_client,
        session_factory=async_session_factory,
        stream_key=settings.REDIS_STREAM_KEY,
    )
    ingest_task = asyncio.create_task(ingestion_worker.run())
    logger.info("StreamIngestionWorker background task started.")

    # 3. 启动后台 ChunkerWorker (纯规则分块与单次向量化)
    chunker_worker = ChunkerWorker(
        session_factory=async_session_factory,
    )
    chunker_task = asyncio.create_task(chunker_worker.run())
    logger.info("ChunkerWorker background task started.")

    # 4. 可选启动 Telethon MTProto Userbot 旁路全量监听
    userbot_listener = None
    if settings.TELETHON_ENABLED:
        try:
            userbot_listener = TelethonUserbotListener(redis_client=redis_client)
            await userbot_listener.start()
            logger.info("Telethon MTProto Userbot listener started.")
        except Exception as e:
            logger.error(f"Failed to start Telethon Userbot listener: {e}")

    # 5. 初始化 Bot 客户端与 Dispatcher
    bot = Bot(
        token=settings.TELEGRAM_BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = create_dispatcher(
        session_factory=async_session_factory,
        redis_client=redis_client,
    )

    # 6. 启动后台 ProactiveWorker (AI 自助加入群聊讨论守护进程)
    proactive_worker = ProactiveWorker(
        bot=bot,
        session_factory=async_session_factory,
        redis_client=redis_client,
    )
    proactive_task = asyncio.create_task(proactive_worker.start())
    logger.info("ProactiveWorker background task started.")

    # 7. 自动注册 Telegram 快捷命令菜单 (/ask 等)
    await setup_bot_commands(bot)

    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info("Received shutdown signal, stopping...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            pass

    try:
        logger.info("Starting aiogram polling loop...")
        polling_task = asyncio.create_task(dp.start_polling(bot))

        # 等待中断信号或 polling 终止
        _done, pending = await asyncio.wait(
            [polling_task, asyncio.create_task(stop_event.wait())],
            return_when=asyncio.FIRST_COMPLETED,
        )

        for t in pending:
            t.cancel()

    finally:
        logger.info("Initiating graceful shutdown for background workers...")
        # 1. 软停止通知：通知各个 Worker 不再拉取新批次
        ingestion_worker.stop()
        chunker_worker.stop()
        proactive_worker.stop()

        worker_tasks = [ingest_task, chunker_task, proactive_task]
        if userbot_listener:
            try:
                await userbot_listener.stop()
            except Exception as e:
                logger.warning("Error stopping userbot listener: %s", e)

        # 2. 优雅等待后台任务完成当前正在处理的批次（最多等待 8 秒）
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

        # 3. 任务彻底停稳后，再关闭底层网络连接与客户端
        await bot.session.close()
        await close_redis_client()
        await litellm.close_litellm_async_clients()
        logger.info("Memoflow gracefully stopped.")


if __name__ == "__main__":
    asyncio.run(main())
