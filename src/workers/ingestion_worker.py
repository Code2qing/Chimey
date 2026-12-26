import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db.repositories import (
    ChatRepository,
    MessageRepository,
    UserRepository,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.db.repositories import (
    user_repo as default_user_repo,
)
from src.services.global_config import get_global_config
from src.workers.lifecycle import StoppableWorkerMixin

logger = logging.getLogger("chimey.ingestion")


class StreamIngestionWorker(StoppableWorkerMixin):
    """Redis Stream 消费者组批量落库 Worker

    批量从 Redis Stream 拉取消息：
    1. 幂等维护 Chat 记录（防止 ForeignKeyViolationError）；
    2. 增量维护 User 全局档案与历史别名池（穿透更名）；
    3. 批量执行 Message 幂等插入；
    4. 确认 XACK。
    """

    def __init__(
        self,
        redis_client: aioredis.Redis,
        session_factory: async_sessionmaker,
        stream_key: str | None = None,
        group_name: str = "db_ingest_group",
        consumer_name: str = "worker_1",
        chat_repo: ChatRepository = default_chat_repo,
        message_repo: MessageRepository = default_message_repo,
        user_repo: UserRepository = default_user_repo,
    ):
        self.redis = redis_client
        self.session_factory = session_factory
        self.stream_key = stream_key or settings.REDIS_STREAM_KEY
        self.group_name = group_name
        self.consumer_name = consumer_name
        self.chat_repo = chat_repo
        self.message_repo = message_repo
        self.user_repo = user_repo
        self._init_lifecycle()

    async def setup_group(self) -> None:
        """初始化消费者组（幂等创建）"""
        try:
            await self.redis.xgroup_create(self.stream_key, self.group_name, id="0", mkstream=True)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def process_batch(
        self,
        count: int = 100,
        block: int | None = 1000,
        stream_id: str = ">",
    ) -> int:
        """拉取并处理一批消息

        :param stream_id: ">" 读新消息；"0" 只读本消费者的 pending 历史
            （启动重放用，此时不传 block，server 直接返回不阻塞）
        """
        entries = await self.redis.xreadgroup(
            groupname=self.group_name,
            consumername=self.consumer_name,
            streams={self.stream_key: stream_id},
            count=count,
            block=block,
        )
        if not entries:
            return 0

        total_processed = 0
        for _, stream_messages in entries:
            if not stream_messages:
                continue

            msg_ids: list[Any] = []
            db_records: list[dict[str, Any]] = []
            chat_map: dict[int, str] = {}
            user_records: list[dict[str, Any]] = []

            for msg_id, raw_fields in stream_messages:
                fields = {
                    (k.decode() if isinstance(k, bytes) else k): (
                        v.decode() if isinstance(v, bytes) else v
                    )
                    for k, v in raw_fields.items()
                }
                msg_ids.append(msg_id)

                raw_meta = fields.get("media_meta", "{}")
                try:
                    if isinstance(raw_meta, str):
                        media_meta = json.loads(raw_meta)
                    elif isinstance(raw_meta, dict):
                        media_meta = raw_meta
                    else:
                        media_meta = {}
                except Exception:
                    media_meta = {}

                cid = int(fields["chat_id"])
                chat_map[cid] = fields.get("chat_title", "Telegram Group")

                uid = int(fields["user_id"])
                full_name = fields.get("full_name", "Unknown")
                username = fields.get("username") or None

                user_records.append(
                    {
                        "user_id": uid,
                        "full_name": full_name,
                        "username": username,
                    }
                )

                reply_to_id = fields.get("reply_to_message_id")
                db_records.append(
                    {
                        "chat_id": cid,
                        "message_id": int(fields["message_id"]),
                        "user_id": uid,
                        "username": username,
                        "full_name": full_name,
                        "reply_to_message_id": int(reply_to_id) if reply_to_id else None,
                        "text": fields.get("text", ""),
                        "media_type": fields.get("media_type", "text"),
                        "media_meta": media_meta,
                        "created_at": datetime.fromisoformat(fields["created_at"]),
                        "is_bot": (
                            fields.get("is_bot") in ("1", "True", True)
                            or fields.get("is_bot_reply") in ("1", "True", True)
                        ),
                        "is_self": fields.get("is_self") in ("1", "True", True),
                        "chunked": False,
                    }
                )

            if not db_records:
                continue

            start_time = time.perf_counter()
            async with self.session_factory.begin() as session:
                # 1. 优先幂等维护群组信息 (Upsert Chat)，消除外键约束报错
                chat_values = [{"chat_id": cid, "title": title} for cid, title in chat_map.items()]
                await self.chat_repo.upsert_chats_batch(session, chat_values)

                # 2. 自动增量维护用户与历史别名池 (Upsert User Aliases，毫秒级无 LLM 开销)
                await self.user_repo.upsert_users_batch(session, user_records)

                # 3. 执行 PostgreSQL 批量幂等插入（单条极速写入，不在此处消耗 Embedding）
                await self.message_repo.bulk_insert_idempotent(session, db_records)

            # 4. 确认 XACK
            await self.redis.xack(self.stream_key, self.group_name, *msg_ids)
            total_processed += len(msg_ids)
            elapsed_ms = (time.perf_counter() - start_time) * 1000

            logger.info(
                "📥 [Batch Ingested] %d messages across %d chats | DB commit & XACK in %.1fms",
                len(msg_ids),
                len(chat_map),
                elapsed_ms,
            )

        return total_processed

    async def drain_pending(self, count: int = 100) -> int:
        """启动时重放本消费者未 ack 的 pending 消息，返回重放条数。

        覆盖崩溃/异常停机时"已投递未 ack"的缺口；入库幂等，重放安全。
        """
        total = 0
        while self.running:
            # "0" 表示只读 pending 历史；不传 block，server 直接返回不阻塞
            n = await self.process_batch(count=count, block=None, stream_id="0")
            if n == 0:
                break
            total += n
        return total

    async def run(self) -> None:
        """常驻执行循环"""
        await self.setup_group()
        logger.info("StreamIngestionWorker consumer loop started on group '%s'", self.group_name)
        # 启动时先重放 pending：覆盖上次崩溃/异常停机时已投递未 ack 的消息。
        # 入库幂等，重放安全；失败只记日志，不阻塞主循环启动。
        try:
            recovered = await self.drain_pending()
            if recovered:
                logger.info(
                    "🔄 [Pending Recovered] %d pending messages replayed on startup", recovered
                )
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error("❌ [Pending Recovery Error]: %s", e, exc_info=True)
        last_sweep = 0.0
        try:
            while self.running:
                try:
                    # 定期重捞 pending：覆盖"已投递、处理中抛异常、未 XACK"的缺口。
                    # 稳态循环只读 ">" 新消息，PEL 里卡住的消息不靠重启也能被捡回来。
                    # drain_pending 内部 block=None 不阻塞，pending 为空时一次空读即返回。
                    sweep_interval = get_global_config().stream_pending_sweep_seconds
                    now = time.monotonic()
                    if now - last_sweep >= sweep_interval:
                        last_sweep = now
                        swept = await self.drain_pending()
                        if swept:
                            logger.info(
                                "🔄 [Pending Swept] %d pending messages recovered in main loop",
                                swept,
                            )
                    await self.process_batch()
                except Exception as e:
                    logger.error("❌ [IngestionWorker Error]: %s", e, exc_info=True)
                    if await self._wait_or_stop(1.0):
                        break
        except asyncio.CancelledError:
            pass
