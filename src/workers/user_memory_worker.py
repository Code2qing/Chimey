"""后台用户记忆异步提炼与短期状态过期清理守护 Worker（Phase 2）。"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db.repositories import (
    ChatRepository,
    DialogueChunkRepository,
    LLMRepository,
    UserMemoryRepository,
)
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import chunk_repo as default_chunk_repo
from src.db.repositories import llm_repo as default_llm_repo
from src.db.repositories import user_memory_repo as default_um_repo
from src.db.repositories.chunk_hydration import fetch_messages_for_chunks
from src.db.session import SessionFactory
from src.db.user_memory_models import UserMemory
from src.services.global_config import get_global_config
from src.services.llm_config import LLMConfigError, resolve_chat_llm_config
from src.services.llm_types import ResolvedMemoryModelConfig
from src.services.user_memory.constants import (
    DEFAULT_EXTRACT_BATCH_MAX_CHARS,
    DEFAULT_EXTRACT_BATCH_MAX_CHUNKS,
    DEFAULT_MEMORY_WORKER_INTERVAL_SECONDS,
    DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT,
    DEFAULT_USER_MEMORY_MAX_ITEMS,
    MEMORY_MODE_AUTO_BACKGROUND,
)
from src.services.user_memory.extractor import (
    PreparedChunkBatch,
    apply_extraction_ops,
    call_extraction_llm,
    prepare_chunks_for_extraction,
)
from src.utils.timezone import get_safe_zone_info
from src.workers.lifecycle import StoppableWorkerMixin

logger = logging.getLogger("chimey.user_memory.worker")

_BACKOFF_BASE_SECONDS = 60.0
_BACKOFF_MAX_SECONDS = 600.0


@dataclass(slots=True)
class _PreparedChatJob:
    chat_id: int
    timezone_str: str
    max_items: int
    last_chunk_id: int
    today_str: str
    current_daily_runs: int
    batch: PreparedChunkBatch
    existing_memories: dict[int, list[UserMemory]]
    model_cfg: ResolvedMemoryModelConfig


def _today_str_in_tz(timezone_str: str, now_utc: datetime) -> str:
    tz = get_safe_zone_info(timezone_str)
    return now_utc.astimezone(tz).strftime("%Y-%m-%d")


class UserMemoryWorker(StoppableWorkerMixin):
    """定期清理过期短期状态记忆，并为 auto_background 群组增量提炼 DialogueChunk。

    UoW 事务边界：短只读会话拉取待处理分块与现有记忆 -> 释放连接后调外部 LLM -> 短写事务应用 Patch、推进游标并落账。
    """

    def __init__(
        self,
        session_factory: SessionFactory | async_sessionmaker,
        *,
        poll_interval: float | None = None,
        chat_repo: ChatRepository = default_chat_repo,
        chunk_repo: DialogueChunkRepository = default_chunk_repo,
        um_repo: UserMemoryRepository = default_um_repo,
        llm_repo: LLMRepository = default_llm_repo,
    ) -> None:
        self.session_factory = session_factory
        self._poll_interval_override = poll_interval
        self.chat_repo = chat_repo
        self.chunk_repo = chunk_repo
        self.um_repo = um_repo
        self.llm_repo = llm_repo
        self._init_lifecycle()
        self._backoff_until: dict[int, float] = {}
        self._consecutive_failures: dict[int, int] = {}

    def _is_in_backoff(self, chat_id: int) -> bool:
        return time.monotonic() < self._backoff_until.get(chat_id, 0.0)

    def _record_failure_backoff(self, chat_id: int) -> float:
        fails = self._consecutive_failures.get(chat_id, 0) + 1
        self._consecutive_failures[chat_id] = fails
        delay = min(_BACKOFF_BASE_SECONDS * (2 ** (fails - 1)), _BACKOFF_MAX_SECONDS)
        self._backoff_until[chat_id] = time.monotonic() + delay
        return delay

    def _clear_failure_backoff(self, chat_id: int) -> None:
        self._consecutive_failures.pop(chat_id, None)
        self._backoff_until.pop(chat_id, None)

    @property
    def poll_interval(self) -> float:
        if self._poll_interval_override is not None:
            return self._poll_interval_override
        return float(
            getattr(
                get_global_config(),
                "user_memory_worker_interval_seconds",
                DEFAULT_MEMORY_WORKER_INTERVAL_SECONDS,
            )
        )

    async def _expire_stale_once(self) -> int:
        async with self.session_factory.begin() as session:
            return await self.um_repo.expire_stale_memories(session)

    async def _advance_cursor_no_llm(
        self,
        chat_id: int,
        *,
        last_chunk_id: int,
        today_str: str,
        current_daily_runs: int,
    ) -> None:
        async with self.session_factory.begin() as session:
            await self.um_repo.upsert_cursor(
                session,
                chat_id,
                last_processed_chunk_id=last_chunk_id,
                last_run_at=None,
                daily_extract_runs=current_daily_runs,
                daily_reset_date=today_str,
            )

    async def _collect_batch_from_chunks(
        self,
        session: Any,
        chat_id: int,
        chunks: list[Any],
        tz_str: str,
    ) -> tuple[PreparedChunkBatch | None, int]:
        """按分块边界回查原始消息并过滤噪声，返回 (batch, last_consumed_chunk_id)。"""
        msgs_by_chunk = await fetch_messages_for_chunks(session, chunks, include_users=True)
        candidate_uids = sorted(
            {
                int(m["user_id"])
                for msg_list in msgs_by_chunk.values()
                for m in msg_list
                if isinstance(m.get("user_id"), int)
            }
        )
        settings_map = await self.um_repo.get_settings_for_users(session, chat_id, candidate_uids)
        opted_out = {
            uid
            for uid, st in settings_map.items()
            if not st.memory_enabled or not st.auto_extract_enabled
        }
        max_chars = int(
            getattr(
                get_global_config(),
                "user_memory_extract_batch_max_chars",
                DEFAULT_EXTRACT_BATCH_MAX_CHARS,
            )
        )
        return prepare_chunks_for_extraction(
            chunks,
            msgs_by_chunk,
            opted_out_user_ids=opted_out,
            timezone_str=tz_str,
            max_chars=max_chars,
        )

    async def _prepare_chat_job(self, chat: Any) -> _PreparedChatJob | None:
        """短只读阶段：检查游标/日限、聚合分块并预筛；无需调 LLM 时原地推进游标并返回 None。"""
        chat_id = int(chat.chat_id)
        tz_str = str(getattr(chat, "timezone", None) or "Asia/Shanghai")
        max_items = int(
            getattr(chat, "user_memory_max_items", DEFAULT_USER_MEMORY_MAX_ITEMS)
            or DEFAULT_USER_MEMORY_MAX_ITEMS
        )
        daily_limit = int(
            getattr(chat, "user_memory_daily_extract_limit", DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT)
        )
        if daily_limit <= 0:
            return None

        now_utc = datetime.now(UTC)
        today_str = _today_str_in_tz(tz_str, now_utc)
        last_id = 0
        cur_runs = 0

        async with self.session_factory() as session:
            cursor = await self.um_repo.get_cursor(session, chat_id)
            if cursor is None:
                last_id = await self.chunk_repo.get_latest_chunk_id(session, chat_id)
            else:
                last_id = int(cursor.last_processed_chunk_id or 0)
                cur_runs = (
                    int(cursor.daily_extract_runs or 0)
                    if cursor.daily_reset_date == today_str
                    else 0
                )
                if cur_runs >= daily_limit:
                    return None
                chunks = await self.chunk_repo.get_chunks_after_id(
                    session, chat_id, last_id, limit=DEFAULT_EXTRACT_BATCH_MAX_CHUNKS
                )
                if not chunks:
                    return None
                batch, consumed_chunk_id = await self._collect_batch_from_chunks(
                    session, chat_id, chunks, tz_str
                )
                if batch is not None:
                    existing_memories = await self.um_repo.list_active_for_users(
                        session, chat_id, batch.participant_user_ids
                    )
                    try:
                        llm_cfg = await resolve_chat_llm_config(session, chat_id, self.llm_repo)
                    except LLMConfigError as exc:
                        logger.warning("群组 %s 后台记忆提炼跳过（LLM 未就绪）: %s", chat_id, exc)
                        return None
                    return _PreparedChatJob(
                        chat_id=chat_id,
                        timezone_str=tz_str,
                        max_items=max_items,
                        last_chunk_id=consumed_chunk_id,
                        today_str=today_str,
                        current_daily_runs=cur_runs,
                        batch=batch,
                        existing_memories=existing_memories,
                        model_cfg=llm_cfg.effective_memory,
                    )
                last_id = consumed_chunk_id

        await self._advance_cursor_no_llm(
            chat_id,
            last_chunk_id=last_id,
            today_str=today_str,
            current_daily_runs=cur_runs,
        )
        return None

    @staticmethod
    def _is_chat_disabled_for_background(live_chat: Any) -> bool:
        """在写锁内复核群组是否已删除、停用或切出 auto_background 模式。"""
        if live_chat is None:
            return True
        raw_live_mode = getattr(live_chat, "user_memory_mode", None)
        raw_live_active = getattr(live_chat, "is_active", None)
        return isinstance(raw_live_mode, str) and (
            raw_live_active is False or raw_live_mode != MEMORY_MODE_AUTO_BACKGROUND
        )

    async def process_chat_once(self, chat: Any) -> int:
        """处理单个 auto_background 群组的一批新增分块，返回落库操作条数。"""
        chat_id = int(chat.chat_id)
        if self._is_in_backoff(chat_id):
            return 0
        job = await self._prepare_chat_job(chat)
        if job is None:
            return 0

        ops, usage = await call_extraction_llm(
            job.batch, job.existing_memories, job.model_cfg
        )
        now_utc = datetime.now(UTC)
        async with self.session_factory.begin() as session:
            # 先加群行排他锁再复核群状态与模式，消除与管理员切换模式之间的 TOCTOU 竞态
            if hasattr(self.um_repo, "lock_chat_for_write"):
                await self.um_repo.lock_chat_for_write(session, job.chat_id)
            live_chat = await self.chat_repo.get_chat(session, job.chat_id)
            if self._is_chat_disabled_for_background(live_chat):
                applied = 0
            else:
                raw_max = getattr(live_chat, "user_memory_max_items", None)
                effective_max_items = (
                    raw_max
                    if isinstance(raw_max, int) and not isinstance(raw_max, bool)
                    else job.max_items
                )
                applied = await apply_extraction_ops(
                    session,
                    chat_id=job.chat_id,
                    ops=ops,
                    evidence_by_msg_id=job.batch.evidence_by_msg_id,
                    max_items=effective_max_items,
                    um_repo=self.um_repo,
                    already_locked=True,
                )
                await self.um_repo.upsert_cursor(
                    session,
                    job.chat_id,
                    last_processed_chunk_id=job.last_chunk_id,
                    last_run_at=now_utc,
                    daily_extract_runs=job.current_daily_runs + 1,
                    daily_reset_date=job.today_str,
                )
            if usage is not None:
                await self.llm_repo.record_usage(
                    session=session,
                    chat_id=job.chat_id,
                    scene="user_memory_extract",
                    counts_toward_quota=False,
                    provider_name=usage.provider_name,
                    model_key=usage.model_key,
                    prompt_tokens=usage.prompt_tokens,
                    cached_tokens=usage.cached_tokens,
                    completion_tokens=usage.completion_tokens,
                    credits_cost=usage.credits_cost,
                )
        self._clear_failure_backoff(job.chat_id)
        logger.info(
            "🪪 [UserMemoryWorker] Chat %s extracted %d memory ops (chunk<=%d)",
            job.chat_id,
            applied,
            job.last_chunk_id,
        )
        return applied

    async def run_once(self) -> int:
        """执行一轮全局过期清理与 auto_background 群组增量提炼，返回总落库记忆操作数。"""
        expired = await self._expire_stale_once()
        if expired > 0:
            logger.info("🪪 [UserMemoryWorker] Expired %d stale short-term status memories.", expired)

        async with self.session_factory() as session:
            chats = await self.chat_repo.list_auto_background_memory_chats(session)

        total_applied = 0
        for chat in chats:
            if not self.running:
                break
            cid = getattr(chat, "chat_id", None)
            try:
                total_applied += await self.process_chat_once(chat)
            except Exception as exc:
                delay = self._record_failure_backoff(int(cid)) if isinstance(cid, int) else 0.0
                logger.error(
                    "❌ [UserMemoryWorker] Chat %s extraction failed (backoff=%.0fs): %s",
                    cid,
                    delay,
                    exc,
                    exc_info=True,
                )
        return total_applied

    async def run(self) -> None:
        """常驻后台循环。"""
        logger.info("UserMemoryWorker background loop started (interval=%.1fs)", self.poll_interval)
        try:
            while self.running:
                try:
                    await self.run_once()
                except Exception as exc:
                    logger.error("❌ [UserMemoryWorker Error]: %s", exc, exc_info=True)
                if await self._wait_or_stop(self.poll_interval):
                    break
        except asyncio.CancelledError:
            pass
