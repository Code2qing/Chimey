import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db.repositories import (
    ChatRepository,
    DialogueChunkRepository,
    MessageRepository,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.repositories import (
    chunk_repo as default_chunk_repo,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.services.embedding import EmbeddingService
from src.utils.timezone import format_datetime_for_chat

logger = logging.getLogger("memoflow.chunker")

MAX_SINGLE_MESSAGE_LENGTH = 500
SILENCE_TRIGGER_SECONDS = 300  # 5 分钟
SILENCE_MIN_MESSAGES = 8       # 静默期最少 8 条
CAPACITY_TRIGGER_COUNT = 25    # 容量上限强制分块


class ChunkerWorker:
    """纯规则会话分块与整块单次向量化 Worker

    双触发窗口机制：
    1. 静默期触发：最新未分块消息距离当前 > 5分钟且未分块消息 >= 8 条
    2. 容量上限触发：未分块消息达到 25 条时立即打包
    对单条长消息实施 500 字符硬截断，整块仅生成一次 Embedding，零 LLM 摘要调用。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker,
        embedding_service: EmbeddingService | None = None,
        poll_interval: float = 10.0,
        message_repo: MessageRepository | None = None,
        chunk_repo: DialogueChunkRepository | None = None,
        chat_repo: ChatRepository | None = None,
        recent_days: int | None = settings.CHUNKER_RECENT_DAYS,
    ):
        self.session_factory = session_factory
        self.embedding_service = embedding_service or EmbeddingService()
        self.poll_interval = poll_interval
        self.message_repo = message_repo or default_message_repo
        self.chunk_repo = chunk_repo or default_chunk_repo
        self.chat_repo = chat_repo or default_chat_repo
        self.recent_days = recent_days
        self.running = True

    def _get_cutoff_time(self) -> datetime | None:
        """根据配置的 recent_days 计算时间截止阈值 (UTC)，超出此窗口的历史消息不处理"""
        if self.recent_days is not None and self.recent_days > 0:
            return datetime.now(UTC) - timedelta(days=self.recent_days)
        return None

    async def run_once(self) -> int:
        """执行一次全量群组切片扫描与处理，返回成功切片的分块数量"""
        start_time = self._get_cutoff_time()
        async with self.session_factory() as session:
            chat_ids = await self.message_repo.get_unchunked_chat_ids(
                session, start_time=start_time
            )

        chunks_created = 0
        for chat_id in chat_ids:
            created = await self.process_chat_chunks(chat_id)
            chunks_created += created

        return chunks_created

    async def process_chat_chunks(self, chat_id: int) -> int:
        """检查特定群组是否满足切片触发条件并执行分块"""
        start_time = self._get_cutoff_time()
        async with self.session_factory() as session:
            count, latest_msg_time = await self.message_repo.get_unchunked_stats(
                session, chat_id, start_time=start_time
            )

            if not count or count < SILENCE_MIN_MESSAGES:
                return 0

            now_utc = datetime.now(UTC)
            # 确保 latest_msg_time 具备时区信息以做比对
            if latest_msg_time and latest_msg_time.tzinfo is None:
                latest_msg_time = latest_msg_time.replace(tzinfo=UTC)

            time_diff_seconds = (now_utc - latest_msg_time).total_seconds() if latest_msg_time else 0

            # 触发条件判断
            is_capacity_trigger = count >= CAPACITY_TRIGGER_COUNT
            is_silence_trigger = (time_diff_seconds >= SILENCE_TRIGGER_SECONDS) and (
                count >= SILENCE_MIN_MESSAGES
            )

            if not (is_capacity_trigger or is_silence_trigger):
                return 0

            # 拉取这批待分块的消息（最多一次取 30 条，仅在时间窗口内）
            batch_limit = min(count, 30)
            messages = await self.message_repo.get_unchunked_batch(
                session, chat_id, limit=batch_limit, start_time=start_time
            )

            if not messages:
                return 0

            # 获取该群时区设定
            chat_record = await self.chat_repo.get_chat(session, chat_id)
            timezone_str = chat_record.timezone if chat_record else "Asia/Shanghai"

            # 纯规则拼接 raw_content 并防御性截断单条超长发言（按群本地时区格式化时间）
            content_lines: list[str] = []
            msg_ids: list[int] = []
            for m in messages:
                msg_ids.append(m.id)
                text_content = m.text or ""
                if len(text_content) > MAX_SINGLE_MESSAGE_LENGTH:
                    text_content = text_content[:MAX_SINGLE_MESSAGE_LENGTH] + "...[已截断]"

                time_str = format_datetime_for_chat(m.created_at, timezone_str)
                speaker = m.full_name or m.username or "Unknown"
                reply_prefix = (
                    f" [reply_to: {m.reply_to_message_id}]"
                    if m.reply_to_message_id
                    else ""
                )
                content_lines.append(
                    f"[message_id: {m.message_id}]{reply_prefix} [{time_str}] {speaker}: {text_content}"
                )

            raw_content = "\n".join(content_lines)

            # 单次生成整个分块的 Embedding 向量
            embed_start = time.perf_counter()
            embedding_vec = await self.embedding_service.get_embedding(raw_content)
            embed_time = time.perf_counter() - embed_start

            # 提取本分块涉及的所有不可变发言人 user_id
            participant_user_ids = list({m.user_id for m in messages})

            # 开启事务：通过 chunk_repo 插入分块，并通过 message_repo 批量标记 chunked=True
            await self.chunk_repo.create_chunk(
                session=session,
                chat_id=chat_id,
                raw_content=raw_content,
                start_message_id=messages[0].message_id,
                end_message_id=messages[-1].message_id,
                start_time=messages[0].created_at,
                end_time=messages[-1].created_at,
                embedding=embedding_vec,
                participant_user_ids=participant_user_ids,
            )
            await self.message_repo.mark_messages_chunked(session, msg_ids)
            await session.commit()

            start_str = format_datetime_for_chat(messages[0].created_at, timezone_str)
            end_str = format_datetime_for_chat(messages[-1].created_at, timezone_str)
            trigger_reason = (
                f"capacity ({len(messages)} msgs)"
                if is_capacity_trigger
                else f"silence ({int(time_diff_seconds)}s, {len(messages)} msgs)"
            )
            logger.info(
                "🧩 [Chunk Created] Chat: %s | Trigger: %s | Range: %s ~ %s | Embedding: %d-dim in %.2fs",
                chat_id,
                trigger_reason,
                start_str,
                end_str,
                len(embedding_vec),
                embed_time,
            )
            return 1

    async def run(self) -> None:
        """常驻后台切片服务循环"""
        logger.info("ChunkerWorker background loop started (polling every %.1fs)", self.poll_interval)
        while self.running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("❌ [ChunkerWorker Error]: %s", e, exc_info=True)
            await asyncio.sleep(self.poll_interval)

    def stop(self) -> None:
        self.running = False
