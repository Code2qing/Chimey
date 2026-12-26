"""Message 表的异步分块扫描查询 Mixin（与检索/上下文逻辑解耦，控制单文件体积）。"""

from datetime import datetime

from sqlalchemy import func, literal, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat, Message


class MessageChunkingMixin:
    """为 MessageRepository 提供基于部分索引的高效未分块消息轮询与标记能力。"""

    async def get_unchunked_chat_ids(
        self,
        session: AsyncSession,
        start_time: datetime | None = None,
    ) -> list[int]:
        """查询所有存在未分块消息的 chat_id。

        使用 JOIN LATERAL (... LIMIT 1) ON true 阻止 PostgreSQL 将 EXISTS 拉平为
        Hash Semi Join，确保恒定走 Nested Loop + idx_messages_unchunked_chat_created 首页早停。
        """
        conditions = [Message.chat_id == Chat.chat_id, Message.chunked.is_(False)]
        if start_time is not None:
            conditions.append(Message.created_at >= start_time)
        sub = select(literal(1)).where(*conditions).limit(1).lateral()
        stmt = select(Chat.chat_id).select_from(Chat).join(sub, true())
        res = await session.execute(stmt)
        return [row[0] for row in res.fetchall()]

    async def get_unchunked_stats(
        self,
        session: AsyncSession,
        chat_id: int,
        start_time: datetime | None = None,
        max_count: int | None = None,
    ) -> tuple[int, datetime | None]:
        """获取某群未分块消息数量与最新消息时间。

        传入 `max_count > 0` 时仅倒序扫描部分索引前 N 项再汇总，避免海量积压下全量回表 COUNT；
        传入 `max_count == 0` 直接返回 `(0, None)`；传入负数抛出 `ValueError`。
        """
        if max_count is not None:
            if max_count < 0:
                raise ValueError("max_count 必须为非负整数")
            if max_count == 0:
                return (0, None)

        conditions = [Message.chat_id == chat_id, Message.chunked.is_(False)]
        if start_time is not None:
            conditions.append(Message.created_at >= start_time)

        if max_count is not None:
            subq = (
                select(Message.created_at.label("created_at"))
                .where(*conditions)
                .order_by(Message.created_at.desc())
                .limit(max_count)
                .subquery()
            )
            stmt = select(func.count(), func.max(subq.c.created_at)).select_from(subq)
        else:
            stmt = select(func.count(), func.max(Message.created_at)).where(*conditions)
        res = await session.execute(stmt)
        row = res.fetchone()
        return (int(row[0] or 0), row[1]) if row is not None else (0, None)

    async def get_unchunked_batch(
        self,
        session: AsyncSession,
        chat_id: int,
        limit: int = 30,
        start_time: datetime | None = None,
    ) -> list[Message]:
        """获取某群未分块消息批次（可指定起始时间过滤）。"""
        conditions = [Message.chat_id == chat_id, Message.chunked.is_(False)]
        if start_time is not None:
            conditions.append(Message.created_at >= start_time)

        stmt = (
            select(Message)
            .where(*conditions)
            .order_by(Message.created_at.asc(), Message.message_id.asc())
            .limit(limit)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def mark_messages_chunked(
        self, session: AsyncSession, message_db_ids: list[int]
    ) -> None:
        """批量标记消息已被分块处理。"""
        if not message_db_ids:
            return
        stmt = update(Message).where(Message.id.in_(message_db_ids)).values(chunked=True)
        await session.execute(stmt)
