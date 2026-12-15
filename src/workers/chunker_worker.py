import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker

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
from src.db.session import SessionFactory
from src.services.global_config import get_global_config
from src.services.global_config_specs import DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH
from src.utils.timezone import format_datetime_for_chat
from src.utils.tokenizer import tokenize_messages_for_search

logger = logging.getLogger("chimey.chunker")

MAX_SINGLE_MESSAGE_LENGTH = DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH
SILENCE_TRIGGER_SECONDS = 300  # 5 分钟
SILENCE_MIN_MESSAGES = 8       # 静默期最少 8 条
CAPACITY_TRIGGER_COUNT = 25    # 容量上限强制分块
STATS_LOOKAHEAD_LIMIT = max(30, CAPACITY_TRIGGER_COUNT)  # 有界倒序探测上限，避免数百万积压全群 COUNT(*)


class ChunkerWorker:
    """纯规则全量会话分块 Worker（与 Embedding 向量化彻底解耦）

    双触发窗口机制：
    1. 静默期触发：最新未分块消息距离当前 > 5 分钟且未分块消息 >= 8 条
    2. 容量上限触发：未分块消息达到 25 条时立即打包
    始终生成 raw_content + jieba 预分词 search_text（embedding=None），零 API 开销、
    BM25 全文记忆 100% 实时覆盖；开启 Embedding 后由 EmbeddingWorker 后台异步补齐向量。
    """

    def __init__(
        self,
        session_factory: SessionFactory | async_sessionmaker,
        poll_interval: float = 10.0,
        message_repo: MessageRepository = default_message_repo,
        chunk_repo: DialogueChunkRepository = default_chunk_repo,
        chat_repo: ChatRepository = default_chat_repo,
    ):
        self.session_factory = session_factory
        self.poll_interval = poll_interval
        self.message_repo = message_repo
        self.chunk_repo = chunk_repo
        self.chat_repo = chat_repo
        self.running = True

    async def run_once(self) -> int:
        """执行一次全量群组纯文本分块扫描与处理，返回成功生成的分块数量。"""
        async with self.session_factory() as session:
            chat_ids = await self.message_repo.get_unchunked_chat_ids(session)

        chunks_created = 0
        for chat_id in chat_ids:
            created = await self.process_chat_chunks(chat_id)
            chunks_created += created
        return chunks_created

    @staticmethod
    def _evaluate_trigger(count: int, latest_msg_time: datetime | None) -> str | None:
        """评估未分块统计是否满足容量或静默期触发条件，返回触发原因描述。"""
        if not count or count < SILENCE_MIN_MESSAGES:
            return None
        if latest_msg_time and latest_msg_time.tzinfo is None:
            latest_msg_time = latest_msg_time.replace(tzinfo=UTC)
        time_diff_seconds = (
            (datetime.now(UTC) - latest_msg_time).total_seconds() if latest_msg_time else 0
        )
        if count >= CAPACITY_TRIGGER_COUNT:
            return f"capacity ({count} msgs)"
        if time_diff_seconds >= SILENCE_TRIGGER_SECONDS:
            return f"silence ({int(time_diff_seconds)}s, {count} msgs)"
        return None

    @staticmethod
    def _format_chunk_content(
        messages: list,
        timezone_str: str,
        max_single_message_length: int | None = None,
    ) -> str:
        """按规范化格式拼接消息为分块文本并按全局配置截断超长单条。"""
        max_len = (
            get_global_config().chunker_single_message_max_length
            if max_single_message_length is None
            else max_single_message_length
        )
        content_lines: list[str] = []
        for m in messages:
            text_content = m.text or ""
            if max_len > 0 and len(text_content) > max_len:
                text_content = text_content[:max_len] + "...[已截断]"
            time_str = format_datetime_for_chat(m.created_at, timezone_str)
            speaker = m.full_name or m.username or "Unknown"
            reply_prefix = f" [reply_to: {m.reply_to_message_id}]" if m.reply_to_message_id else ""
            content_lines.append(
                f"[message_id: {m.message_id}]{reply_prefix} [{time_str}] {speaker}: {text_content}"
            )
        return "\n".join(content_lines)

    async def _fetch_chunk_candidates(self, chat_id: int) -> tuple[list, str, str] | None:
        """短只读会话：检查触发条件并拉取待分块消息与群时区。"""
        async with self.session_factory() as session:
            count, latest_msg_time = await self.message_repo.get_unchunked_stats(
                session, chat_id, max_count=STATS_LOOKAHEAD_LIMIT
            )
            trigger_label = self._evaluate_trigger(count, latest_msg_time)
            if not trigger_label:
                return None

            messages = await self.message_repo.get_unchunked_batch(
                session, chat_id, limit=min(count, STATS_LOOKAHEAD_LIMIT)
            )
            if not messages:
                return None

            chat_record = await self.chat_repo.get_chat(session, chat_id)
            timezone_str = chat_record.timezone if chat_record else "Asia/Shanghai"
            prefix = "capacity" if trigger_label.startswith("capacity") else "silence"
            reason = (
                f"{prefix} ({len(messages)} msgs)"
                if prefix == "capacity"
                else trigger_label.rsplit("(", 1)[0]
                + f"({trigger_label.split('(', 1)[1].split(',')[0]}, {len(messages)} msgs)"
            )
            return messages, timezone_str, reason

    async def _persist_chunk(
        self,
        chat_id: int,
        messages: list,
        raw_content: str,
        search_text: str,
    ) -> None:
        """短原子写事务：写入纯文本分块（embedding=None）并批量标记消息已分块。"""
        msg_ids = [m.id for m in messages]
        participant_user_ids = list({m.user_id for m in messages})
        async with self.session_factory.begin() as session:
            await self.chunk_repo.create_chunk(
                session=session,
                chat_id=chat_id,
                raw_content=raw_content,
                search_text=search_text,
                start_message_id=messages[0].message_id,
                end_message_id=messages[-1].message_id,
                start_time=messages[0].created_at,
                end_time=messages[-1].created_at,
                embedding=None,
                participant_user_ids=participant_user_ids,
            )
            await self.message_repo.mark_messages_chunked(session, msg_ids)

    async def process_chat_chunks(self, chat_id: int) -> int:
        """检查特定群组是否满足切片触发条件并生成纯文本分块。"""
        candidates = await self._fetch_chunk_candidates(chat_id)
        if not candidates:
            return 0
        messages, timezone_str, trigger_reason = candidates
        max_msg_len = get_global_config().chunker_single_message_max_length
        raw_content = self._format_chunk_content(
            messages, timezone_str, max_single_message_length=max_msg_len
        )
        search_text = tokenize_messages_for_search(messages, max_message_length=max_msg_len)
        await self._persist_chunk(chat_id, messages, raw_content, search_text)

        start_str = format_datetime_for_chat(messages[0].created_at, timezone_str)
        end_str = format_datetime_for_chat(messages[-1].created_at, timezone_str)
        logger.info(
            "🧩 [Chunk Created] Chat: %s | Trigger: %s | Range: %s ~ %s (BM25 ready, embedding pending)",
            chat_id,
            trigger_reason,
            start_str,
            end_str,
        )
        return 1

    async def run(self) -> None:
        """常驻后台分块服务循环。"""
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
