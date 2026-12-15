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

logger = logging.getLogger("chimey.embedder")

_UNSET: object = object()
DEFAULT_EMBED_BATCH_SIZE = 8
DEFAULT_MAX_BATCHES_PER_TICK = 2
MIN_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 300.0


class EmbeddingWorker:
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
        self.running = True
        self._warned_unconfigured = False
        self._backoff_until: float = 0.0
        self._consecutive_failures: int = 0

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

    async def _embed_one_batch(self, cutoff: datetime | None) -> int:
        async with self.session_factory() as session:
            chunks = await self.chunk_repo.get_unembedded_chunks(
                session, cutoff_time=cutoff, limit=self.batch_size
            )
        if not chunks:
            return 0

        t_start = time.perf_counter()
        snap_before = self._snapshot_config()
        texts = [c.raw_content for c in chunks]
        vectors = await self.embedding_service.get_embeddings(texts)
        # 在途请求期间若管理员关闭开关或切换了模型/地址，放弃回写避免不同向量空间混用
        if not self._is_ready() or self._snapshot_config() != snap_before:
            logger.info("⏸️ [EmbeddingWorker] 请求期间配置已变更或关闭，丢弃过期批次写回。")
            return 0
        id_to_vector = {chunk.id: vec for chunk, vec in zip(chunks, vectors, strict=True)}
        async with self.session_factory.begin() as session:
            updated = await self.chunk_repo.update_chunk_embeddings(session, id_to_vector)
        elapsed = time.perf_counter() - t_start
        logger.info(
            "🧠 [Embedding Backfilled] Count: %d | Dim: %d | Time: %.2fs",
            updated,
            len(vectors[0]) if vectors else 0,
            elapsed,
        )
        return updated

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
                count = await self._embed_one_batch(cutoff)
            except Exception as exc:
                self._record_failure_backoff(exc)
                break
            self._reset_backoff()
            total_embedded += count
            if count < self.batch_size:
                break
        return total_embedded

    async def run(self) -> None:
        """常驻后台异步向量化服务循环。"""
        logger.info(
            "EmbeddingWorker background loop started (poll=%.1fs, batch=%d)",
            self.poll_interval,
            self.batch_size,
        )
        while self.running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("❌ [EmbeddingWorker Error]: %s", exc, exc_info=True)
            await asyncio.sleep(self.poll_interval)

    def stop(self) -> None:
        self.running = False
