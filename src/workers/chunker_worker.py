import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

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
from src.services.embedding import EmbeddingService
from src.services.embedding import embedding_service as default_embedding_service
from src.services.global_config import get_global_config
from src.services.global_config_specs import DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH
from src.utils.timezone import format_datetime_for_chat
from src.utils.tokenizer import tokenize_messages_for_search

logger = logging.getLogger("memoflow.chunker")

MAX_SINGLE_MESSAGE_LENGTH = DEFAULT_CHUNKER_SINGLE_MESSAGE_MAX_LENGTH
SILENCE_TRIGGER_SECONDS = 300  # 5 分钟
SILENCE_MIN_MESSAGES = 8       # 静默期最少 8 条
CAPACITY_TRIGGER_COUNT = 25    # 容量上限强制分块
_UNSET: object = object()


class ChunkerWorker:
    """纯规则会话分块与整块单次向量化 Worker

    双触发窗口机制：
    1. 静默期触发：最新未分块消息距离当前 > 5分钟且未分块消息 >= 8 条
    2. 容量上限触发：未分块消息达到 25 条时立即打包
    对单条长消息实施 500 字符硬截断，整块仅生成一次 Embedding，零 LLM 摘要调用。
    """

    def __init__(
        self,
        session_factory: SessionFactory | async_sessionmaker,
        embedding_service: EmbeddingService = default_embedding_service,
        poll_interval: float = 10.0,
        message_repo: MessageRepository = default_message_repo,
        chunk_repo: DialogueChunkRepository = default_chunk_repo,
        chat_repo: ChatRepository = default_chat_repo,
        recent_days: int | None | object = _UNSET,
    ):
        self.session_factory = session_factory
        self.embedding_service = embedding_service
        self.poll_interval = poll_interval
        self.message_repo = message_repo
        self.chunk_repo = chunk_repo
        self.chat_repo = chat_repo
        self._recent_days_override = recent_days
        self.running = True
        self._warned_unconfigured = False

    def _ensure_embedding_configured(self) -> bool:
        """检查 Embedding 服务是否已配置，未配置时仅首次记录告警并跳过切片。"""
        if getattr(self.embedding_service, "is_configured", True):
            self._warned_unconfigured = False
            return True
        if not self._warned_unconfigured:
            logger.warning(
                "⏸️ [ChunkerWorker] Embedding 模型或 API Base 尚未配置，暂跳过长期记忆分块；"
                "请在超管私聊控制台【⚙️ 全局配置 -> 🧠 向量与检索】完成配置。"
            )
            self._warned_unconfigured = True
        return False

    @property
    def recent_days(self) -> int | None:
        if self._recent_days_override is not _UNSET:
            return self._recent_days_override  # type: ignore[return-value]
        return get_global_config().chunker_recent_days

    @recent_days.setter
    def recent_days(self, value: int | None) -> None:
        self._recent_days_override = value

    def _get_cutoff_time(self) -> datetime | None:
        """根据配置的 recent_days 计算时间截止阈值 (UTC)，超出此窗口的历史消息不处理"""
        days = self.recent_days
        if days is not None and days > 0:
            return datetime.now(UTC) - timedelta(days=days)
        return None

    async def run_once(self) -> int:
        """执行一次全量群组切片扫描与处理，返回成功切片的分块数量"""
        if not self._ensure_embedding_configured():
            return 0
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

    @staticmethod
    def _evaluate_trigger(count: int, latest_msg_time: datetime | None) -> str | None:
        """评估未分块统计是否满足容量或静默期触发条件，返回触发原因描述"""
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
        """按规范化格式拼接消息为分块文本并按全局配置截断超长单条"""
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

    async def _fetch_chunk_candidates(
        self, chat_id: int, start_time: datetime | None
    ) -> tuple[list, str, str] | None:
        """短只读会话：检查触发条件并拉取待分块消息与群时区"""
        async with self.session_factory() as session:
            count, latest_msg_time = await self.message_repo.get_unchunked_stats(
                session, chat_id, start_time=start_time
            )
            trigger_label = self._evaluate_trigger(count, latest_msg_time)
            if not trigger_label:
                return None

            messages = await self.message_repo.get_unchunked_batch(
                session, chat_id, limit=min(count, 30), start_time=start_time
            )
            if not messages:
                return None

            chat_record = await self.chat_repo.get_chat(session, chat_id)
            timezone_str = chat_record.timezone if chat_record else "Asia/Shanghai"
            prefix = "capacity" if trigger_label.startswith("capacity") else "silence"
            reason = (
                f"{prefix} ({len(messages)} msgs)"
                if prefix == "capacity"
                else trigger_label.rsplit("(", 1)[0] + f"({trigger_label.split('(', 1)[1].split(',')[0]}, {len(messages)} msgs)"
            )
            return messages, timezone_str, reason

    async def _persist_chunk(
        self,
        chat_id: int,
        messages: list,
        raw_content: str,
        search_text: str,
        embedding_vec: list[float],
    ) -> None:
        """短原子写事务：写入向量分块并批量标记消息已分块"""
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
                embedding=embedding_vec,
                participant_user_ids=participant_user_ids,
            )
            await self.message_repo.mark_messages_chunked(session, msg_ids)

    async def process_chat_chunks(self, chat_id: int) -> int:
        """检查特定群组是否满足切片触发条件并执行分块（读/计算/写三段隔离）"""
        if not self._ensure_embedding_configured():
            return 0
        candidates = await self._fetch_chunk_candidates(chat_id, self._get_cutoff_time())
        if not candidates:
            return 0
        messages, timezone_str, trigger_reason = candidates
        max_msg_len = get_global_config().chunker_single_message_max_length
        raw_content = self._format_chunk_content(
            messages, timezone_str, max_single_message_length=max_msg_len
        )
        search_text = tokenize_messages_for_search(messages, max_message_length=max_msg_len)

        embed_start = time.perf_counter()
        embedding_vec = await self.embedding_service.get_embedding(raw_content)
        embed_time = time.perf_counter() - embed_start

        await self._persist_chunk(chat_id, messages, raw_content, search_text, embedding_vec)

        start_str = format_datetime_for_chat(messages[0].created_at, timezone_str)
        end_str = format_datetime_for_chat(messages[-1].created_at, timezone_str)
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
