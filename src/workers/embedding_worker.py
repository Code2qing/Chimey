"""独立异步向量补全 Worker：按时间从新到旧限速补齐 embedding_recent_days 窗口内 NULL 向量分块。"""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db.repositories import DialogueChunkRepository
from src.db.repositories import chunk_repo as default_chunk_repo
from src.db.session import SessionFactory
from src.services.embedding import (
    EmbeddingDimensionMismatchError,
    EmbeddingService,
)
from src.services.embedding import embedding_service as default_embedding_service
from src.services.global_config import get_global_config
from src.services.llm.errors import LLMAuthError, LLMRateLimitError
from src.workers.lifecycle import StoppableWorkerMixin

logger = logging.getLogger("chimey.embedder")

_UNSET: object = object()
DEFAULT_EMBED_BATCH_SIZE = 8
DEFAULT_MAX_BATCHES_PER_TICK = 2
MIN_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 300.0


class EmbeddingWorker(StoppableWorkerMixin):
    """后台异步向量化 Worker（与纯文本 ChunkerWorker 彻底解耦）。

    工作机制：
    - 仅在 `embedding_enabled = True` 且模型/API Base 已配置时运行；
    - 读取 `embedding_recent_days` 窗口（None 表示全量），按 `end_time DESC` 从新到旧补齐；
    - 每轮限速处理小批量（默认每次 8 块、最多 2 批），遇 429/鉴权/维度/网络异常自动退避，
      绝不阻塞新消息分块与 BM25 全文检索。
    """

    def __init__(
        self,
        session_factory: SessionFactory | async_sessionmaker,
        embedding_service: EmbeddingService = default_embedding_service,
        chunk_repo: DialogueChunkRepository = default_chunk_repo,
        poll_interval: float = 10.0,
        batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
        max_batches_per_tick: int = DEFAULT_MAX_BATCHES_PER_TICK,
        recent_days: int | None | object = _UNSET,
    ) -> None:
        self.session_factory = session_factory
        self.embedding_service = embedding_service
        self.chunk_repo = chunk_repo
        self.poll_interval = poll_interval
        self.batch_size = max(1, batch_size)
        self.max_batches_per_tick = max(1, max_batches_per_tick)
        self._recent_days_override = recent_days
        self._init_lifecycle()
        self._warned_unconfigured = False
        self._backoff_until: float = 0.0
        self._consecutive_failures: int = 0
        self._scan_cursor: tuple[datetime, int] | None = None

    @property
    def recent_days(self) -> int | None:
        if self._recent_days_override is not _UNSET:
            return self._recent_days_override  # type: ignore[return-value]
        return get_global_config().embedding_recent_days

    def _get_cutoff_time(self) -> datetime | None:
        days = self.recent_days
        if days is not None and days > 0:
            return datetime.now(UTC) - timedelta(days=days)
        return None

    def _is_ready(self) -> bool:
        if not self.embedding_service.is_enabled:
            self._warned_unconfigured = False
            self._reset_backoff()
            return False
        if not self.embedding_service.is_configured:
            if not self._warned_unconfigured:
                logger.warning(
                    "⏸️ [EmbeddingWorker] Embedding 开关已开启，但尚未填完模型或 API Base，暂跳过补全。"
                )
                self._warned_unconfigured = True
            return False
        self._warned_unconfigured = False
        return True

    def _reset_backoff(self) -> None:
        self._consecutive_failures = 0
        self._backoff_until = 0.0

    def _record_failure_backoff(self, exc: Exception) -> float:
        self._consecutive_failures += 1
        delay = min(MAX_BACKOFF_SECONDS, MIN_BACKOFF_SECONDS * (2 ** (self._consecutive_failures - 1)))
        self._backoff_until = time.monotonic() + delay
        if isinstance(exc, (EmbeddingDimensionMismatchError, LLMAuthError)):
            logger.error("⏸️ [EmbeddingWorker] 配置或维度异常，暂停 %.0fs：%s", delay, exc)
        elif isinstance(exc, LLMRateLimitError):
            logger.warning("⏳ [EmbeddingWorker] 上游触发 429 限流，退避 %.0fs 后重试：%s", delay, exc)
        else:
            logger.warning("⚠️ [EmbeddingWorker] 批量向量化异常，退避 %.0fs：%s", delay, exc)
        return delay

    def _snapshot_config(self) -> tuple[str | None, str | None]:
        return (
            getattr(self.embedding_service, "model", None),
            getattr(self.embedding_service, "api_base", None),
        )

    async def _embed_one_batch(
        self,
        cutoff: datetime | None,
        cursor: tuple[datetime, int] | None = None,
    ) -> tuple[int, int, tuple[datetime, int] | None]:
        """执行单批向量补全，返回 (写回条数, 拉取分块数, 下一游标或 None)。"""
        query_kwargs: dict[str, object] = {"cutoff_time": cutoff, "limit": self.batch_size}
        if cursor is not None:
            query_kwargs["before_end_time"] = cursor[0]
            query_kwargs["before_id"] = cursor[1]

        async with self.session_factory() as session:
            chunks = await self.chunk_repo.get_unembedded_chunks(session, **query_kwargs)
            if not chunks:
                return 0, 0, None
            content_map = await self.chunk_repo.hydrate_chunks(
                session,
                chunks,
                max_single_message_length=get_global_config().chunker_single_message_max_length,
            )

        fetched_count = len(chunks)
        last_chunk = chunks[-1]
        last_end_time = getattr(last_chunk, "end_time", None)
        last_id = getattr(last_chunk, "id", None)
        tail_cursor = (
            (last_end_time, int(last_id))
            if last_end_time is not None and last_id is not None
            else None
        )

        hydratable = [(c, content_map[c.id]) for c in chunks if content_map.get(c.id)]
        missing_ids = [c.id for c in chunks if not content_map.get(c.id)]
        if missing_ids:
            logger.warning(
                "⚠️ [EmbeddingWorker] 以下分块在 messages 表中无对应正文，跳过本轮向量化并推进游标: %s",
                missing_ids,
            )
        if not hydratable:
            # 整批均为无源消息分块时推进 keyset 游标，防止永久卡死阻塞更早的分块
            next_cursor = tail_cursor if fetched_count >= self.batch_size else None
            return 0, fetched_count, next_cursor

        t_start = time.perf_counter()
        snap_before = self._snapshot_config()
        texts = [text for _, text in hydratable]
        vectors = await self.embedding_service.get_embeddings(texts)
        # 在途请求期间若管理员关闭开关或切换了模型/地址，放弃回写避免不同向量空间混用
        if not self._is_ready() or self._snapshot_config() != snap_before:
            logger.info("⏸️ [EmbeddingWorker] 请求期间配置已变更或关闭，丢弃过期批次写回。")
            return 0, fetched_count, None
        id_to_vector = {
            chunk.id: vec for (chunk, _), vec in zip(hydratable, vectors, strict=True)
        }
        async with self.session_factory.begin() as session:
            updated = await self.chunk_repo.update_chunk_embeddings(session, id_to_vector)
        elapsed = time.perf_counter() - t_start
        logger.info(
            "🧠 [Embedding Backfilled] Count: %d | Dim: %d | Time: %.2fs",
            updated,
            len(vectors[0]) if vectors else 0,
            elapsed,
        )
        # 本批存在跳过的空分块时推进游标，避免下批反复捞到同一批空分块
        next_cursor = tail_cursor if (missing_ids and fetched_count >= self.batch_size) else None
        return updated, fetched_count, next_cursor

    async def run_once(self) -> int:
        """执行一轮受控小批量异步向量补全，返回本次写回的分块数。"""
        if not self._is_ready():
            return 0
        if time.monotonic() < self._backoff_until:
            return 0

        cutoff = self._get_cutoff_time()
        total_embedded = 0
        for _ in range(self.max_batches_per_tick):
            if not self.running or not self._is_ready():
                break
            try:
                count, fetched, next_cursor = await self._embed_one_batch(
                    cutoff, cursor=self._scan_cursor
                )
            except Exception as exc:
                self._record_failure_backoff(exc)
                break
            self._reset_backoff()
            self._scan_cursor = next_cursor
            total_embedded += count
            if fetched < self.batch_size:
                # 已经扫到窗口尾部，重置游标以便下一轮重新从最新分块开始
                self._scan_cursor = None
                break
        return total_embedded

    async def run(self) -> None:
        """常驻后台异步向量化服务循环。"""
        logger.info(
            "EmbeddingWorker background loop started (poll=%.1fs, batch=%d)",
            self.poll_interval,
            self.batch_size,
        )
        try:
            while self.running:
                try:
                    await self.run_once()
                except Exception as exc:
                    logger.error("❌ [EmbeddingWorker Error]: %s", exc, exc_info=True)
                if await self._wait_or_stop(self.poll_interval):
                    break
        except asyncio.CancelledError:
            pass
