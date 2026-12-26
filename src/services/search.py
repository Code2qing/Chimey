"""两阶段混合检索与 Rerank 精排服务。"""

import logging
import time
from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import DialogueChunkRepository
from src.db.repositories import chunk_repo as default_chunk_repo
from src.services.embedding import EmbeddingService
from src.services.embedding import embedding_service as default_embedding_service
from src.services.global_config import get_global_config
from src.services.rerank import execute_rerank_request
from src.utils import format_duration

logger = logging.getLogger(__name__)


def _accumulate_rrf_rows(
    rows: list[Any],
    rrf_k: int,
    rrf_scores: dict[int, float],
    chunk_data: dict[int, dict[str, Any]],
    *,
    chat_id: int,
) -> None:
    """按排名将单路召回分块累加至 RRF 评分表与去重字典。"""
    for rank, row in enumerate(rows):
        cid = row.id
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (rrf_k + rank + 1))
        if cid not in chunk_data:
            row_chat_id = getattr(row, "chat_id", None)
            chunk_data[cid] = {
                "id": cid,
                "chat_id": row_chat_id if isinstance(row_chat_id, int) else chat_id,
                "start_message_id": getattr(row, "start_message_id", None),
                "end_message_id": getattr(row, "end_message_id", None),
                "start_time": row.start_time,
                "end_time": row.end_time,
            }


class HybridSearchService:
    """两阶段混合检索与 Rerank 精排服务

    第一阶段：pgvector 余弦向量距离 + pg_textsearch (BM25 + 本地 jieba 分词) 关键词检索，通过 RRF (Reciprocal Rank Fusion) 融合初筛 Top-15
    第二阶段：Cross-Encoder Reranker 精排获取 Top-3，网络异常或未配置时平滑降级回退
    """

    def __init__(
        self,
        embedding_service: EmbeddingService = default_embedding_service,
        chunk_repo: DialogueChunkRepository = default_chunk_repo,
        rerank_enabled: bool | None = None,
        rerank_model: str | None = None,
        rerank_api_base: str | None = None,
        rerank_api_key: str | None = None,
        rrf_k: int = 60,
    ):
        self.embedding_service = embedding_service
        self.chunk_repo = chunk_repo
        self._rerank_enabled_override = rerank_enabled
        self._rerank_model_override = rerank_model
        self._rerank_api_base_override = (
            rerank_api_base.strip().rstrip("/") if rerank_api_base is not None else None
        )
        self._rerank_api_key_override = rerank_api_key
        self.rrf_k = rrf_k

    @property
    def rerank_enabled(self) -> bool:
        if self._rerank_enabled_override is not None:
            return self._rerank_enabled_override
        return get_global_config().rerank_enabled

    @property
    def rerank_model(self) -> str:
        if self._rerank_model_override is not None:
            return self._rerank_model_override.strip()
        return (get_global_config().rerank_model or "").strip()

    @property
    def rerank_api_base(self) -> str:
        if self._rerank_api_base_override is not None:
            return self._rerank_api_base_override.strip().rstrip("/")
        return (get_global_config().rerank_api_base or "").strip().rstrip("/")

    @property
    def rerank_api_key(self) -> str:
        if self._rerank_api_key_override is not None:
            return self._rerank_api_key_override.strip()
        return (get_global_config().rerank_api_key or "").strip()

    @property
    def is_rerank_active(self) -> bool:
        """当前是否已启用且完整配置了 Stage-2 Rerank 精排。"""
        return bool(
            self.rerank_enabled
            and self.rerank_api_key
            and self.rerank_api_base
            and self.rerank_model
        )

    async def search(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        participant_user_id: int | None = None,
        participant_user_ids: Sequence[int] | None = None,
        first_stage_limit: int = 25,
        final_limit: int = 5,
        start_time: Any | None = None,
        end_time: Any | None = None,
        timezone_str: str = "Asia/Shanghai",
    ) -> list[dict[str, Any]]:
        """执行两阶段检索返回最相关的会话分块（支持特定发言人 user_id 过滤与时间范围过滤）"""
        if not query.strip():
            return []
        t_total_start = time.perf_counter()
        query_vector, embed_elapsed = await self.compute_query_embedding(query)
        s1_start = time.perf_counter()
        candidates = await self.retrieve_stage1(
            session=session,
            chat_id=chat_id,
            query=query,
            query_vector=query_vector,
            embed_elapsed=embed_elapsed,
            participant_user_id=participant_user_id,
            participant_user_ids=participant_user_ids,
            candidate_limit=first_stage_limit,
            final_limit=final_limit,
            start_time=start_time,
            end_time=end_time,
            timezone_str=timezone_str,
        )
        return await self.finalize_rerank(
            chat_id=chat_id,
            query=query,
            candidates=candidates,
            final_limit=final_limit,
            s1_elapsed=time.perf_counter() - s1_start,
            t_total_start=t_total_start,
        )

    async def compute_query_embedding(self, query: str) -> tuple[list[float] | None, float]:
        """在数据库连接外预计算查询向量；开关关闭、未配置或失败时平滑降级为纯 BM25"""
        if not query.strip():
            return None, 0.0
        is_enabled = getattr(self.embedding_service, "is_enabled", True)
        is_configured = getattr(self.embedding_service, "is_configured", True)
        if not is_enabled or not is_configured:
            reason = "disabled" if not is_enabled else "not configured"
            logger.info(
                "[HybridSearch Degradation] Embedding is %s, degrading to pure pg_textsearch BM25 keyword search.",
                reason,
            )
            return None, 0.0
        t_start = time.perf_counter()
        try:
            vec = await self.embedding_service.get_query_embedding(query)
            return vec, time.perf_counter() - t_start
        except Exception as e:
            logger.warning(
                "[HybridSearch Degradation] Embedding API failed (%s), degrading to pure pg_textsearch BM25 keyword search.",
                e,
            )
            return None, time.perf_counter() - t_start

    def _log_search_done(
        self, chat_id: int, t_ref: float, s1_elapsed: float, stage2_tag: str, count: int
    ) -> None:
        logger.info(
            "🏁 [HybridSearch Done] Chat: %s | Total: %s (Stage-1: %s, Stage-2: %s) | Returned: %d",
            chat_id,
            format_duration(time.perf_counter() - t_ref),
            format_duration(s1_elapsed),
            stage2_tag,
            count,
        )

    async def finalize_rerank(
        self,
        chat_id: int,
        query: str,
        candidates: list[dict[str, Any]],
        final_limit: int,
        s1_elapsed: float = 0.0,
        t_total_start: float | None = None,
    ) -> list[dict[str, Any]]:
        """在数据库连接外执行 Stage-2 Cross-Encoder Rerank 并带优雅降级保护"""
        t_ref = t_total_start if t_total_start is not None else time.perf_counter()
        if not candidates:
            self._log_search_done(chat_id, t_ref, s1_elapsed, "skipped [0 candidates]", 0)
            return []
        if len(candidates) <= 1:
            self._log_search_done(chat_id, t_ref, s1_elapsed, "skipped [<=1 candidate]", len(candidates))
            return candidates
        if not self.is_rerank_active:
            fallback = candidates[:final_limit]
            self._log_search_done(chat_id, t_ref, s1_elapsed, "disabled", len(fallback))
            return fallback
        return await self._run_rerank_with_fallback(chat_id, query, candidates, final_limit, s1_elapsed, t_ref)

    async def _run_rerank_with_fallback(
        self,
        chat_id: int,
        query: str,
        candidates: list[dict[str, Any]],
        final_limit: int,
        s1_elapsed: float,
        t_total_start: float,
    ) -> list[dict[str, Any]]:
        s2_start = time.perf_counter()
        try:
            reranked = await self._second_stage_rerank(query=query, candidates=candidates, top_n=final_limit)
            s2_elapsed = time.perf_counter() - s2_start
            logger.info(
                "🎯 [HybridSearch Stage-2] Chat: %s | Model: %s | Time: %s | Candidates: %d -> Top-%d",
                chat_id, self.rerank_model or "Unknown", format_duration(s2_elapsed), len(candidates), len(reranked),
            )
            self._log_search_done(chat_id, t_total_start, s1_elapsed, format_duration(s2_elapsed), len(reranked))
            return reranked
        except Exception as e:
            s2_elapsed = time.perf_counter() - s2_start
            logger.warning("[Rerank Degradation Warning] Rerank failed after %s (%s), falling back to RRF Top-%d", format_duration(s2_elapsed), e, final_limit)
            fallback = candidates[:final_limit]
            self._log_search_done(chat_id, t_total_start, s1_elapsed, f"{format_duration(s2_elapsed)} [failed]", len(fallback))
            return fallback

    def _merge_rrf(
        self, vec_rows: list[Any], bm25_rows: list[Any], candidate_limit: int, *, chat_id: int
    ) -> list[dict[str, Any]]:
        """基于 RRF 算法将向量与 BM25 文本两路召回结果无参数加权合并"""
        rrf_scores: dict[int, float] = {}
        chunk_data: dict[int, dict[str, Any]] = {}
        _accumulate_rrf_rows(vec_rows, self.rrf_k, rrf_scores, chunk_data, chat_id=chat_id)
        _accumulate_rrf_rows(bm25_rows, self.rrf_k, rrf_scores, chunk_data, chat_id=chat_id)
        sorted_ids = sorted(rrf_scores.keys(), key=lambda cid: rrf_scores[cid], reverse=True)
        return [chunk_data[cid] for cid in sorted_ids[:candidate_limit]]

    async def _hydrate_candidates(
        self,
        session: AsyncSession,
        candidates: list[dict[str, Any]],
        *,
        timezone_str: str,
    ) -> list[dict[str, Any]]:
        """批量按消息区间回查 messages + users，为候选分块补齐可读正文并过滤空分块。"""
        if not candidates:
            return []
        content_map = await self.chunk_repo.hydrate_chunks(
            session,
            candidates,
            timezone_str=timezone_str,
            max_single_message_length=get_global_config().chunker_single_message_max_length,
        )
        hydrated: list[dict[str, Any]] = []
        for candidate in candidates:
            text = content_map.get(candidate["id"])
            if text:
                hydrated.append({**candidate, "content": text})
        return hydrated

    async def _hydrate_with_topup(
        self,
        session: AsyncSession,
        merged: list[dict[str, Any]],
        *,
        final_limit: int | None,
        timezone_str: str,
    ) -> list[dict[str, Any]]:
        """未开 Rerank 时先回查前 final_limit 条，若遇空分块不足则按需补查后续候选。"""
        if self.is_rerank_active or final_limit is None:
            return await self._hydrate_candidates(session, merged, timezone_str=timezone_str)

        target = max(0, final_limit)
        if target == 0:
            return []

        hydrated: list[dict[str, Any]] = []
        offset = 0
        while len(hydrated) < target and offset < len(merged):
            needed = target - len(hydrated)
            batch = merged[offset : offset + needed]
            offset += len(batch)
            hydrated.extend(
                await self._hydrate_candidates(session, batch, timezone_str=timezone_str)
            )
        return hydrated[:target]

    async def retrieve_stage1(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        query_vector: list[float] | None,
        embed_elapsed: float = 0.0,
        participant_user_id: int | None = None,
        participant_user_ids: Sequence[int] | None = None,
        candidate_limit: int = 15,
        final_limit: int | None = None,
        start_time: Any | None = None,
        end_time: Any | None = None,
        timezone_str: str = "Asia/Shanghai",
    ) -> list[dict[str, Any]]:
        """纯 DB Stage-1 检索：执行向量 + BM25 融合排序，并按需批量回查拼装候选分块正文。"""
        t_stage1_start = time.perf_counter()
        vec_rows, pgvec_elapsed = await self._run_vector_branch(
            session,
            chat_id,
            query_vector,
            candidate_limit,
            participant_user_id,
            participant_user_ids,
            start_time,
            end_time,
        )
        bm25_start = time.perf_counter()
        bm25_kwargs: dict[str, Any] = {
            "session": session,
            "chat_id": chat_id,
            "query": query,
            "limit": candidate_limit,
            "participant_user_id": participant_user_id,
            "start_time": start_time,
            "end_time": end_time,
        }
        if participant_user_ids:
            bm25_kwargs["participant_user_ids"] = participant_user_ids
        bm25_rows = await self.chunk_repo.bm25_search(**bm25_kwargs)
        bm25_elapsed = time.perf_counter() - bm25_start
        merged = self._merge_rrf(vec_rows, bm25_rows, candidate_limit, chat_id=chat_id)
        candidates = await self._hydrate_with_topup(
            session, merged, final_limit=final_limit, timezone_str=timezone_str
        )
        logger.info(
            "🔍 [HybridSearch Stage-1] Chat: %s | Total: %s (Embed: %s, PgVector: %s [%d], BM25: %s [%d]) | Merged Candidates: %d",
            chat_id, format_duration(time.perf_counter() - t_stage1_start + embed_elapsed),
            format_duration(embed_elapsed), format_duration(pgvec_elapsed), len(vec_rows),
            format_duration(bm25_elapsed), len(bm25_rows), len(candidates),
        )
        return candidates

    async def _run_vector_branch(
        self,
        session: AsyncSession,
        chat_id: int,
        query_vector: list[float] | None,
        limit: int,
        participant_user_id: int | None,
        participant_user_ids: Sequence[int] | None,
        start_time: Any | None,
        end_time: Any | None,
    ) -> tuple[list[Any], float]:
        if query_vector is None:
            return [], 0.0
        t_start = time.perf_counter()
        vec_kwargs: dict[str, Any] = {
            "session": session,
            "chat_id": chat_id,
            "query_vector": query_vector,
            "limit": limit,
            "participant_user_id": participant_user_id,
            "start_time": start_time,
            "end_time": end_time,
        }
        if participant_user_ids:
            vec_kwargs["participant_user_ids"] = participant_user_ids
        rows = await self.chunk_repo.vector_search(**vec_kwargs)
        return rows, time.perf_counter() - t_start

    async def _second_stage_rerank(
        self, query: str, candidates: list[dict[str, Any]], top_n: int = 3
    ) -> list[dict[str, Any]]:
        """调用外部兼容 Rerank API 进行 Cross-Encoder 深度重排。"""
        return await execute_rerank_request(
            self.rerank_api_base, self.rerank_api_key, self.rerank_model, query, candidates, top_n
        )


hybrid_search_service = HybridSearchService()

__all__ = ["HybridSearchService", "hybrid_search_service"]
