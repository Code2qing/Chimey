from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat, DialogueChunk, Message
from src.db.repositories.base import BaseRepository


class ChatRepository(BaseRepository[Chat]):
    """群组配置与元数据仓储"""

    def __init__(self):
        super().__init__(Chat)

    async def get_chat(self, session: AsyncSession, chat_id: int) -> Chat | None:
        """根据 chat_id 获取群组记录"""
        stmt = select(Chat).where(Chat.chat_id == chat_id)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def upsert_chat(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str,
        **kwargs: Any,
    ) -> None:
        """单条幂等维护群组记录"""
        values: dict[str, Any] = {"chat_id": chat_id, "title": title, **kwargs}
        stmt = insert(Chat).values(**values)
        update_dict = {k: stmt.excluded[k] for k in values if k != "chat_id"}
        stmt = stmt.on_conflict_do_update(
            index_elements=["chat_id"],
            set_=update_dict,
        )
        await session.execute(stmt)

    async def upsert_chats_batch(
        self,
        session: AsyncSession,
        chat_values: list[dict[str, Any]],
    ) -> None:
        """批量幂等维护群组记录（防止外键冲突）"""
        if not chat_values:
            return
        stmt = insert(Chat).values(chat_values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["chat_id"],
            set_={"title": stmt.excluded.title},
        )
        await session.execute(stmt)

    async def update_timezone(
        self,
        session: AsyncSession,
        chat_id: int,
        timezone: str,
        title: str = "Telegram Group",
    ) -> None:
        """更新群组时区"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, timezone=timezone)

    async def update_system_prompt(
        self,
        session: AsyncSession,
        chat_id: int,
        system_prompt: str | None,
        title: str = "Telegram Group",
    ) -> None:
        """更新或清除群组自定义人设提示词"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, system_prompt=system_prompt)

    async def update_ingestion_source(
        self,
        session: AsyncSession,
        chat_id: int,
        source: str,
        title: str = "Telegram Group",
    ) -> None:
        """更新群组消息导入通道 (bot 或 userbot)"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, ingestion_source=source)

    async def update_is_active(
        self,
        session: AsyncSession,
        chat_id: int,
        is_active: bool,
        title: str = "Telegram Group",
    ) -> None:
        """更新群组是否激活状态"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, is_active=is_active)

    async def list_all_chats(self, session: AsyncSession) -> list[Chat]:
        """获取所有群组列表（按更新时间降序）"""
        stmt = select(Chat).order_by(Chat.updated_at.desc())
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_chat_stats(
        self,
        session: AsyncSession,
        chat_id: int,
    ) -> dict[str, Any]:
        """获取本群配置与统计数据"""
        chat = await self.get_chat(session, chat_id)

        msg_stmt = select(func.count(Message.id)).where(Message.chat_id == chat_id)
        msg_count = (await session.execute(msg_stmt)).scalar() or 0

        chunk_stmt = select(func.count(DialogueChunk.id)).where(DialogueChunk.chat_id == chat_id)
        chunk_count = (await session.execute(chunk_stmt)).scalar() or 0

        return {
            "chat": chat,
            "message_count": msg_count,
            "chunk_count": chunk_count,
        }
