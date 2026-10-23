import logging
import time
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.repositories import (
    DialogueChunkRepository,
)
from src.db.repositories import (
    chunk_repo as default_chunk_repo,
)
from src.services.embedding import EmbeddingService
from src.utils import format_duration

logger = logging.getLogger(__name__)


class HybridSearchService:
    """两阶段混合检索与 Rerank 精排服务

    第一阶段：pgvector 余弦向量距离 + pg_trgm 关键词检索，通过 RRF (Reciprocal Rank Fusion) 融合初筛 Top-15
    第二阶段：Cross-Encoder Reranker 精排获取 Top-3，网络异常或未配置时平滑降级回退
    """

    def __init__(
        self,
        embedding_service: EmbeddingService | None = None,
        chunk_repo: DialogueChunkRepository | None = None,
        rerank_enabled: bool = settings.RERANK_ENABLED,
        rerank_model: str = settings.RERANK_MODEL,
        rerank_api_base: str = settings.RERANK_API_BASE,
        rerank_api_key: str = settings.RERANK_API_KEY,
        rrf_k: int = 60,
    ):
        self.embedding_service = embedding_service or EmbeddingService()
        self.chunk_repo = chunk_repo or default_chunk_repo
        self.rerank_enabled = rerank_enabled
        self.rerank_model = rerank_model
        self.rerank_api_base = rerank_api_base.rstrip("/")
        self.rerank_api_key = rerank_api_key
        self.rrf_k = rrf_k

    async def search(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        participant_user_id: int | None = None,
        alias_names: list[str] | None = None,
        first_stage_limit: int = 25,
        final_limit: int = 5,
        start_time: Any | None = None,
        end_time: Any | None = None,
    ) -> list[dict[str, Any]]:
        """执行两阶段检索返回最相关的会话分块（支持特定发言人 user_id 过滤、别名展开与时间范围过滤）"""
        if not query.strip():
            return []

        t_total_start = time.perf_counter()

        # 1. 粗排检索：向量多路 + 关键词检索
        s1_start = time.perf_counter()
        candidates = await self._first_stage_retrieval(
            session=session,
            chat_id=chat_id,
            query=query,
            participant_user_id=participant_user_id,
            alias_names=alias_names,
            candidate_limit=first_stage_limit,
            start_time=start_time,
            end_time=end_time,
        )
        s1_elapsed = time.perf_counter() - s1_start

        if not candidates:
            logger.info(
                "🏁 [HybridSearch Done] Chat: %s | Total: %s (Stage-1: %s, Stage-2: skipped [0 candidates]) | Returned: 0",
                chat_id,
                format_duration(time.perf_counter() - t_total_start),
                format_duration(s1_elapsed),
            )
            return []

        # 若候选数量小于等于 1，无需重排直接返回
        if len(candidates) <= 1:
            logger.info(
                "🏁 [HybridSearch Done] Chat: %s | Total: %s (Stage-1: %s, Stage-2: skipped [<=1 candidate]) | Returned: %d",
                chat_id,
                format_duration(time.perf_counter() - t_total_start),
                format_duration(s1_elapsed),
                len(candidates),
            )
            return candidates

        # 若未开启 Rerank 或未配置 Rerank API Key，直接返回粗排 Top-N
        if not self.rerank_enabled or not self.rerank_api_key:
            logger.info(
                "🏁 [HybridSearch Done] Chat: %s | Total: %s (Stage-1: %s, Stage-2: disabled) | Returned: %d",
                chat_id,
                format_duration(time.perf_counter() - t_total_start),
                format_duration(s1_elapsed),
                len(candidates[:final_limit]),
            )
            return candidates[:final_limit]

        # 2. 精排阶段 (Rerank) 带优雅降级保护
        s2_start = time.perf_counter()
        try:
            reranked = await self._second_stage_rerank(
                query=query,
                candidates=candidates,
                top_n=final_limit,
            )
            s2_elapsed = time.perf_counter() - s2_start
            logger.info(
                "🎯 [HybridSearch Stage-2] Chat: %s | Model: %s | Time: %s | Candidates: %d -> Top-%d",
                chat_id,
                self.rerank_model or "Unknown",
                format_duration(s2_elapsed),
                len(candidates),
                len(reranked),
            )
            logger.info(
                "🏁 [HybridSearch Done] Chat: %s | Total: %s (Stage-1: %s, Stage-2: %s) | Returned: %d",
                chat_id,
                format_duration(time.perf_counter() - t_total_start),
                format_duration(s1_elapsed),
                format_duration(s2_elapsed),
                len(reranked),
            )
            return reranked
        except Exception as e:
            s2_elapsed = time.perf_counter() - s2_start
            logger.warning(
                "[Rerank Degradation Warning] Rerank failed after %s (%s), falling back to RRF Top-%d",
                format_duration(s2_elapsed),
                e,
                final_limit,
            )
            logger.info(
                "🏁 [HybridSearch Done] Chat: %s | Total: %s (Stage-1: %s, Stage-2: %s [failed]) | Returned: %d",
                chat_id,
                format_duration(time.perf_counter() - t_total_start),
                format_duration(s1_elapsed),
                format_duration(s2_elapsed),
                len(candidates[:final_limit]),
            )
            return candidates[:final_limit]

    def _merge_rrf(
        self,
        vec_rows: list[Any],
        trgm_rows: list[Any],
        candidate_limit: int,
    ) -> list[dict[str, Any]]:
        """基于 RRF 算法将向量与文本两路召回结果无参数加权合并"""
        rrf_scores: dict[int, float] = {}
        chunk_data: dict[int, dict[str, Any]] = {}

        for rank, r in enumerate(vec_rows):
            cid = r.id
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (self.rrf_k + rank + 1))
            if cid not in chunk_data:
                chunk_data[cid] = {
                    "id": cid,
                    "raw_content": r.raw_content,
                    "start_time": r.start_time,
                    "end_time": r.end_time,
                }

        for rank, r in enumerate(trgm_rows):
            cid = r.id
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (self.rrf_k + rank + 1))
            if cid not in chunk_data:
                chunk_data[cid] = {
                    "id": cid,
                    "raw_content": r.raw_content,
                    "start_time": r.start_time,
                    "end_time": r.end_time,
                }

        sorted_ids = sorted(rrf_scores.keys(), key=lambda cid: rrf_scores[cid], reverse=True)
        return [chunk_data[cid] for cid in sorted_ids[:candidate_limit]]

    async def _first_stage_retrieval(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        participant_user_id: int | None = None,
        alias_names: list[str] | None = None,
        candidate_limit: int = 15,
        start_time: Any | None = None,
        end_time: Any | None = None,
    ) -> list[dict[str, Any]]:
        """执行 pgvector 向量检索与 pg_trgm 关键词检索，并通过 RRF 算法合并排序"""
        t_stage1_start = time.perf_counter()

        # 1. 向量相似度检索 (余弦距离 <=>)，附带优雅降级保护
        vec_rows: list[Any] = []
        embed_elapsed = 0.0
        pgvec_elapsed = 0.0
        try:
            # 调用 get_query_embedding 以注入任务 Instruct 前缀，提升检索精度
            t_embed_start = time.perf_counter()
            query_vector = await self.embedding_service.get_query_embedding(query)
            embed_elapsed = time.perf_counter() - t_embed_start

            t_pgvec_start = time.perf_counter()
            vec_rows = await self.chunk_repo.vector_search(
                session=session,
                chat_id=chat_id,
                query_vector=query_vector,
                limit=candidate_limit,
                participant_user_id=participant_user_id,
                start_time=start_time,
                end_time=end_time,
            )
            pgvec_elapsed = time.perf_counter() - t_pgvec_start
        except Exception as e:
            logger.warning(
                "[HybridSearch Degradation] Embedding API failed (%s), degrading to pure pg_trgm keyword search.",
                e,
            )

        # 2. pg_trgm 全文模糊检索（带别名展开与 user_id 过滤）
        trgm_t_start = time.perf_counter()
        trgm_rows = await self.chunk_repo.trgm_search(
            session=session,
            chat_id=chat_id,
            query=query,
            limit=candidate_limit,
            participant_user_id=participant_user_id,
            alias_names=alias_names,
            start_time=start_time,
            end_time=end_time,
        )
        trgm_elapsed = time.perf_counter() - trgm_t_start

        # 3. RRF (Reciprocal Rank Fusion) 无参数融合
        candidates = self._merge_rrf(vec_rows, trgm_rows, candidate_limit)

        logger.info(
            "🔍 [HybridSearch Stage-1] Chat: %s | Total: %s (Embed: %s, PgVector: %s [%d], Trgm: %s [%d]) | Merged Candidates: %d",
            chat_id,
            format_duration(time.perf_counter() - t_stage1_start),
            format_duration(embed_elapsed),
            format_duration(pgvec_elapsed),
            len(vec_rows),
            format_duration(trgm_elapsed),
            len(trgm_rows),
            len(candidates),
        )
        return candidates

    async def _second_stage_rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_n: int = 3,
    ) -> list[dict[str, Any]]:
        """调用外部兼容 Rerank API 进行 Cross-Encoder 深度重排。

        同时原生兼容：
        1. 行业标准 Cohere/SiliconFlow/TEI 协议 (POST /rerank, payload: {model, query, documents, top_n})
        2. Cloudflare Workers AI 协议 (POST .../ai/run/{model}, payload: {query, contexts: [{text}]})
        """
        if not self.rerank_api_key:
            return candidates[:top_n]

        documents = [c["raw_content"] for c in candidates]
        headers = {
            "Authorization": f"Bearer {self.rerank_api_key}",
            "Content-Type": "application/json",
        }

        # 智能识别 Cloudflare Workers AI 与通用标准协议
        is_cloudflare = "api.cloudflare.com" in self.rerank_api_base or (
            bool(self.rerank_model and self.rerank_model.startswith("@cf/"))
        )

        if is_cloudflare:
            base = self.rerank_api_base.rstrip("/")
            model = (self.rerank_model or "").strip()
            if model and base.endswith(model):
                endpoint = base
            elif model and base.endswith("/run"):
                endpoint = f"{base}/{model}"
            elif model and base.endswith("/ai"):
                endpoint = f"{base}/run/{model}"
            elif model:
                endpoint = f"{base}/{model}"
            else:
                endpoint = base

            payload = {
                "query": query,
                "contexts": [{"text": doc} for doc in documents],
            }
        else:
            endpoint = f"{self.rerank_api_base.rstrip('/')}/rerank"
            payload = {
                "model": self.rerank_model,
                "query": query,
                "documents": documents,
                "top_n": top_n,
                "return_documents": False,
            }

        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(endpoint, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()

        reranked_chunks: list[dict[str, Any]] = []

        if is_cloudflare:
            # Cloudflare Workers AI 解析协议:
            # 真实返回: {"result": {"response": [{"id": 0, "score": 0.0004}], "usage": ...}, "success": true}
            res_val = data.get("result")
            raw_list = res_val.get("response") if isinstance(res_val, dict) else res_val
            if isinstance(raw_list, list):
                for r in raw_list:
                    if not isinstance(r, dict):
                        continue
                    idx = r.get("id")
                    score = r.get("score")
                    if idx is not None and isinstance(idx, int) and 0 <= idx < len(candidates):
                        item = dict(candidates[idx])
                        item["relevance_score"] = float(score) if score is not None else 0.0
                        reranked_chunks.append(item)
        else:
            # 行业标准 Cohere / SiliconFlow / TEI 解析协议:
            # 真实返回: {"results": [{"index": 0, "relevance_score": 0.95}]}
            raw_list = data.get("results")
            if isinstance(raw_list, list):
                for r in raw_list:
                    if not isinstance(r, dict):
                        continue
                    idx = r.get("index")
                    score = r.get("relevance_score")
                    if idx is not None and isinstance(idx, int) and 0 <= idx < len(candidates):
                        item = dict(candidates[idx])
                        item["relevance_score"] = float(score) if score is not None else 0.0
                        reranked_chunks.append(item)

        # 确保按重排得分降序排序，并严格截取 top_n 个候选
        reranked_chunks.sort(key=lambda x: x.get("relevance_score", 0.0), reverse=True)
        return reranked_chunks[:top_n] if reranked_chunks else candidates[:top_n]
