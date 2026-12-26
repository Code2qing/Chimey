import inspect
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import DialogueChunk
from src.db.repositories.base import BaseRepository
from src.db.repositories.chunk_hydration import hydrate_chunks_content
from src.db.search_constants import BM25_CHUNKS_INDEX_NAME
from src.utils.formatting import DEFAULT_SINGLE_MESSAGE_MAX_LENGTH
from src.utils.tokenizer import tokenize_query_for_search


def _resolve_participant_ids(
    participant_user_id: int | None,
    participant_user_ids: Sequence[int] | None,
) -> list[int]:
    """合并单用户与多用户参与人过滤参数为去重列表。"""
    ids: list[int] = []
    if participant_user_ids:
        ids.extend(int(uid) for uid in participant_user_ids)
    elif participant_user_id is not None:
        ids.append(int(participant_user_id))
    return list(dict.fromkeys(ids))


def _build_bm25_filters(
    participant_ids: list[int],
    start_time: datetime | None,
    end_time: datetime | None,
    params: dict[str, Any],
) -> tuple[str, str]:
    """构造 BM25 检索的参与者与时间区间过滤子句及绑定参数"""
    user_filter = ""
    if len(participant_ids) == 1:
        user_filter = "AND participant_user_ids @> ARRAY[:p_uid]::bigint[]"
        params["p_uid"] = participant_ids[0]
    elif len(participant_ids) > 1:
        user_filter = "AND participant_user_ids && CAST(:p_uids AS bigint[])"
        params["p_uids"] = participant_ids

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


def _extract_safe_int_scalar(result: Any) -> int:
    val = result.scalar()
    if inspect.iscoroutine(val):
        val.close()
        return 0
    return int(val or 0)


_SET_HNSW_ITERATIVE_SCAN_SQL = text("SET LOCAL hnsw.iterative_scan = relaxed_order;")


class DialogueChunkRepository(BaseRepository[DialogueChunk]):
    """长期会话分块仓储"""

    def __init__(self):
        super().__init__(DialogueChunk)

    async def create_chunk(
        self,
        session: AsyncSession,
        chat_id: int,
        start_message_id: int,
        end_message_id: int,
        start_time: datetime,
        end_time: datetime,
        search_text: str = "",
        embedding: list[float] | None = None,
        participant_user_ids: list[int] | None = None,
    ) -> DialogueChunk:
        """创建并插入会话分块（仅存检索索引与消息边界，正文按需回查 messages + users 拼装）"""
        chunk = DialogueChunk(
            chat_id=chat_id,
            search_text=search_text,
            start_message_id=start_message_id,
            end_message_id=end_message_id,
            start_time=start_time,
            end_time=end_time,
            embedding=embedding,
            participant_user_ids=participant_user_ids or [],
        )
        session.add(chunk)
        return chunk

    async def hydrate_chunks(
        self,
        session: AsyncSession,
        chunks: Sequence[Any],
        *,
        timezone_str: str | None = None,
        max_single_message_length: int = DEFAULT_SINGLE_MESSAGE_MAX_LENGTH,
    ) -> dict[int, str]:
        """批量按消息区间回查 messages + users 并拼装分块可读正文。"""
        return await hydrate_chunks_content(
            session,
            chunks,
            timezone_str=timezone_str,
            max_single_message_length=max_single_message_length,
        )

    async def vector_search(
        self,
        session: AsyncSession,
        chat_id: int,
        query_vector: list[float],
        limit: int = 15,
        participant_user_id: int | None = None,
        participant_user_ids: Sequence[int] | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[Any]:
        """基于 pgvector 余弦距离 (<=>) 进行向量召回（强制过滤 embedding IS NOT NULL）"""
        stmt = (
            select(
                DialogueChunk.id,
                DialogueChunk.chat_id,
                DialogueChunk.start_message_id,
                DialogueChunk.end_message_id,
                DialogueChunk.start_time,
                DialogueChunk.end_time,
            )
            .where(
                DialogueChunk.chat_id == chat_id,
                DialogueChunk.embedding.is_not(None),
            )
        )
        participant_ids = _resolve_participant_ids(participant_user_id, participant_user_ids)
        if len(participant_ids) == 1:
            stmt = stmt.where(DialogueChunk.participant_user_ids.contains(participant_ids))
        elif len(participant_ids) > 1:
            stmt = stmt.where(DialogueChunk.participant_user_ids.overlap(participant_ids))

        if start_time is not None:
            stmt = stmt.where(DialogueChunk.end_time >= start_time)
        if end_time is not None:
            stmt = stmt.where(DialogueChunk.start_time <= end_time)

        stmt = stmt.order_by(DialogueChunk.embedding.cosine_distance(query_vector)).limit(limit)
        # 启用 pgvector 0.8+ 迭代扫描，避免多群共享 HNSW 索引时按 chat_id/发言人/时间后过滤导致召回掉零
        await session.execute(_SET_HNSW_ITERATIVE_SCAN_SQL)
        res = await session.execute(stmt)
        return list(res.fetchall())

    async def bm25_search(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        limit: int = 15,
        participant_user_id: int | None = None,
        participant_user_ids: Sequence[int] | None = None,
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
        participant_ids = _resolve_participant_ids(participant_user_id, participant_user_ids)
        user_sql, time_sql = _build_bm25_filters(
            participant_ids, start_time, end_time, params
        )

        bm25_expr = f"search_text <@> to_bm25query(:query, '{BM25_CHUNKS_INDEX_NAME}')"
        bm25_stmt = text(
            f"""
            SELECT id, chat_id, start_message_id, end_message_id, start_time, end_time,
                   ({bm25_expr}) AS bm25_score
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

    async def get_unembedded_chunks(
        self,
        session: AsyncSession,
        cutoff_time: datetime | None = None,
        limit: int = 16,
        before_end_time: datetime | None = None,
        before_id: int | None = None,
    ) -> list[DialogueChunk]:
        """按时间从新到旧拉取窗口内尚未生成向量的分块（支持 keyset 游标跳过空分块）。"""
        stmt = select(DialogueChunk).where(DialogueChunk.embedding.is_(None))
        if cutoff_time is not None:
            stmt = stmt.where(DialogueChunk.end_time >= cutoff_time)
        if before_end_time is not None and before_id is not None:
            stmt = stmt.where(
                tuple_(DialogueChunk.end_time, DialogueChunk.id) < (before_end_time, before_id)
            )
        stmt = stmt.order_by(DialogueChunk.end_time.desc(), DialogueChunk.id.desc()).limit(limit)
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def update_chunk_embeddings(
        self,
        session: AsyncSession,
        id_to_vector: dict[int, list[float]],
    ) -> int:
        """批量回写已计算好的分块向量。"""
        if not id_to_vector:
            return 0
        updated = 0
        for chunk_id, vec in id_to_vector.items():
            stmt = (
                update(DialogueChunk)
                .where(DialogueChunk.id == chunk_id, DialogueChunk.embedding.is_(None))
                .values(embedding=vec)
            )
            res = await session.execute(stmt)
            updated += int(res.rowcount or 0)
        return updated

    async def count_embedding_stats(
        self,
        session: AsyncSession,
        cutoff_time: datetime | None = None,
    ) -> tuple[int, int]:
        """统计 (全局已向量化分块数, 窗口内待补全向量分块数)。

        避免对 `WHERE embedding IS NOT NULL` 执行全表 Seq Scan：改用
        `COUNT(*)`（走 pkey Index-Only Scan）减去 `WHERE embedding IS NULL`
        （走部分索引 idx_chunks_unembedded_end_time Index-Only Scan）。
        """
        total_stmt = select(func.count()).select_from(DialogueChunk)
        all_unembedded_stmt = (
            select(func.count())
            .select_from(DialogueChunk)
            .where(DialogueChunk.embedding.is_(None))
        )
        total_chunks = _extract_safe_int_scalar(await session.execute(total_stmt))
        all_unembedded = _extract_safe_int_scalar(await session.execute(all_unembedded_stmt))
        embedded_count = max(0, total_chunks - all_unembedded)

        if cutoff_time is None:
            return embedded_count, all_unembedded

        pending_stmt = (
            select(func.count())
            .select_from(DialogueChunk)
            .where(DialogueChunk.embedding.is_(None), DialogueChunk.end_time >= cutoff_time)
        )
        pending_count = _extract_safe_int_scalar(await session.execute(pending_stmt))
        return embedded_count, pending_count

    async def clear_all_embeddings(self, session: AsyncSession) -> int:
        """清空全部存量分块的向量字段（用于更换 Embedding 模型后重新回填）。"""
        stmt = (
            update(DialogueChunk)
            .where(DialogueChunk.embedding.is_not(None))
            .values(embedding=None)
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)

    async def count_chunks_by_chat(self, session: AsyncSession, chat_id: int) -> int:
        """统计某群的分块总数"""
        stmt = select(func.count(DialogueChunk.id)).where(DialogueChunk.chat_id == chat_id)
        res = await session.execute(stmt)
        return res.scalar() or 0

    async def get_chunks_after_id(
        self,
        session: AsyncSession,
        chat_id: int,
        after_chunk_id: int,
        *,
        limit: int = 3,
    ) -> list[DialogueChunk]:
        """按分块 ID 升序拉取某群尚未做后台记忆提炼的新增分块。"""
        stmt = (
            select(DialogueChunk)
            .where(DialogueChunk.chat_id == chat_id, DialogueChunk.id > after_chunk_id)
            .order_by(DialogueChunk.id.asc())
            .limit(max(1, int(limit)))
        )
        return list((await session.execute(stmt)).scalars().all())

    async def get_latest_chunk_id(self, session: AsyncSession, chat_id: int) -> int:
        """获取某群当前最大的分块 ID（无分块时返回 0），用于首次初始化后台提炼游标防历史雪崩。"""
        stmt = select(func.coalesce(func.max(DialogueChunk.id), 0)).where(
            DialogueChunk.chat_id == chat_id
        )
        return int((await session.execute(stmt)).scalar() or 0)
