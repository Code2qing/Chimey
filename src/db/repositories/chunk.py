from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import DialogueChunk
from src.db.repositories.base import BaseRepository


def _build_trgm_filters(
    participant_user_id: int | None,
    start_time: datetime | None,
    end_time: datetime | None,
    alias_names: list[str] | None,
    params: dict[str, Any],
) -> tuple[str, str, str]:
    """构造 trgm 检索的过滤条件子句及绑定参数"""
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

    alias_filter = ""
    if alias_names:
        clauses = []
        for i, a in enumerate(alias_names):
            param_key = f"alias_{i}"
            params[param_key] = f"%{a}%"
            clauses.append(f"raw_content ILIKE :{param_key}")
        if clauses:
            alias_filter = f"OR ({' OR '.join(clauses)})"

    return user_filter, time_filter, alias_filter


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
    ) -> DialogueChunk:
        """创建并插入会话分块（记录不可变参与者 ID 列表）"""
        chunk = DialogueChunk(
            chat_id=chat_id,
            raw_content=raw_content,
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

    async def trgm_search(
        self,
        session: AsyncSession,
        chat_id: int,
        query: str,
        limit: int = 15,
        participant_user_id: int | None = None,
        alias_names: list[str] | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[Any]:
        """基于 pg_trgm 进行全文与模糊关键词召回，支持别名展开、user_id 过滤与时间范围过滤（快速布尔召回，不排序）"""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "kw": f"%{query}%",
            "query": query,
            "limit": limit,
        }
        user_sql, time_sql, alias_sql = _build_trgm_filters(
            participant_user_id, start_time, end_time, alias_names, params
        )

        trgm_stmt = text(
            f"""
            SELECT id, raw_content, start_time, end_time
            FROM dialogue_chunks
            WHERE chat_id = :chat_id
              {user_sql}
              {time_sql}
              AND (raw_content ILIKE :kw OR raw_content % :query {alias_sql})
            LIMIT :limit;
            """
        )
        res = await session.execute(trgm_stmt, params)
        return list(res.fetchall())

    async def count_chunks_by_chat(self, session: AsyncSession, chat_id: int) -> int:
        """统计某群的分块总数"""
        stmt = select(func.count(DialogueChunk.id)).where(DialogueChunk.chat_id == chat_id)
        res = await session.execute(stmt)
        return res.scalar() or 0
