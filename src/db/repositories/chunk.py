from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import DialogueChunk
from src.db.repositories.base import BaseRepository
from src.db.search_constants import BM25_CHUNKS_INDEX_NAME
from src.utils.tokenizer import tokenize_chunk_for_search, tokenize_query_for_search


def _build_bm25_filters(
    participant_user_id: int | None,
    start_time: datetime | None,
    end_time: datetime | None,
    params: dict[str, Any],
) -> tuple[str, str]:
    """构造 BM25 检索的参与者与时间区间过滤子句及绑定参数"""
    user_filter = ""
    if participant_user_id is not None:
        user_filter = "AND participant_user_ids @> ARRAY[:p_uid]::bigint[]"
        params["p_uid"] = participant_user_id

    time_filter = ""
    if start_time is not None:
        time_filter += " AND end_time >= :start_time"
        params["start_time"] = start_time
    if end_time is not None:
        time_filter += " AND start_time <= :end_time"
        params["end_time"] = end_time

    return user_filter, time_filter


def _filter_bm25_hits(rows: list[Any]) -> list[Any]:
    """仅保留 BM25 有效命中行（pg_textsearch 命中得分为负数；过滤 NULL/0.0/正数/NaN）"""
    return [
        row
        for row in rows
        if isinstance((score := getattr(row, "bm25_score", None)), (int, float))
        and not isinstance(score, bool)
        and score < 0
    ]


class DialogueChunkRepository(BaseRepository[DialogueChunk]):
    """长期会话分块仓储"""

    def __init__(self):
        super().__init__(DialogueChunk)

    async def create_chunk(
        self,
        session: AsyncSession,
        chat_id: int,
        raw_content: str,
        start_message_id: int,
        end_message_id: int,
        start_time: datetime,
        end_time: datetime,
        embedding: list[float],
        participant_user_ids: list[int] | None = None,
        search_text: str | None = None,
    ) -> DialogueChunk:
        """创建并插入会话分块（自动生成清洗并分词后的 search_text 与不可变参与者 ID 列表）"""
        resolved_search_text = (
            search_text if search_text is not None else tokenize_chunk_for_search(raw_content)
        )
        chunk = DialogueChunk(
            chat_id=chat_id,
            raw_content=raw_content,
            search_text=resolved_search_text,
            start_message_id=start_message_id,
            end_message_id=end_message_id,
            start_time=start_time,
            end_time=end_time,
            embedding=embedding,
            participant_user_ids=participant_user_ids or [],
        )
        session.add(chunk)
        return chunk

    async def vector_search(
        self,
        session: AsyncSession,
        chat_id: int,
        query_vector: list[float],
        limit: int = 15,
        participant_user_id: int | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[DialogueChunk]:
        """基于 pgvector 余弦距离 (<=>) 进行向量召回，支持按参与者不可变 user_id 与时间范围硬过滤"""
        stmt = (
            select(
                DialogueChunk.id,
                DialogueChunk.raw_content,
                DialogueChunk.start_time,
                DialogueChunk.end_time,
            )
            .where(DialogueChunk.chat_id == chat_id)
        )
        if participant_user_id is not None:
            # 利用 GIN 包含索引 (@>) 强行限定仅召回该用户参与的分块
            stmt = stmt.where(DialogueChunk.participant_user_ids.contains([participant_user_id]))

        if start_time is not None:
            stmt = stmt.where(DialogueChunk.end_time >= start_time)
        if end_time is not None:
            stmt = stmt.where(DialogueChunk.start_time <= end_time)

        stmt = stmt.order_by(DialogueChunk.embedding.cosine_distance(query_vector)).limit(limit)
        res = await session.execute(stmt)
        return list(res.fetchall())  # type: ignore

    async def bm25_search(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        limit: int = 15,
        participant_user_id: int | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[Any]:
        """基于 pg_textsearch (BM25 + 本地 jieba 预分词 search_text) 进行相关性 Top-K 召回"""
        clean_query = tokenize_query_for_search(query)
        if not clean_query:
            return []

        params: dict[str, Any] = {
            "chat_id": chat_id,
            "query": clean_query,
            "limit": limit,
        }
        user_sql, time_sql = _build_bm25_filters(
            participant_user_id, start_time, end_time, params
        )

        # 显式传入字面量索引名以确保 asyncpg generic plan 稳定命中 BM25 索引扫描
        bm25_expr = f"search_text <@> to_bm25query(:query, '{BM25_CHUNKS_INDEX_NAME}')"
        bm25_stmt = text(
            f"""
            SELECT id, raw_content, start_time, end_time, ({bm25_expr}) AS bm25_score
            FROM dialogue_chunks
            WHERE chat_id = :chat_id
              {user_sql}
              {time_sql}
            ORDER BY {bm25_expr}
            LIMIT :limit;
            """
        )
        res = await session.execute(bm25_stmt, params)
        return _filter_bm25_hits(list(res.fetchall()))

    async def count_chunks_by_chat(self, session: AsyncSession, chat_id: int) -> int:
        """统计某群的分块总数"""
        stmt = select(func.count(DialogueChunk.id)).where(DialogueChunk.chat_id == chat_id)
        res = await session.execute(stmt)
        return res.scalar() or 0
