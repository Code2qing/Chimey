"""群级公共常识记忆（黑话、群规、群项目背景）仓储。"""

from __future__ import annotations

import inspect

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat
from src.db.repositories.base import BaseRepository
from src.db.user_memory_constants import (
    DEFAULT_GROUP_MEMORY_CATEGORY,
    STATUS_ACTIVE,
    STATUS_DELETED,
)
from src.db.user_memory_models import GroupMemory


class GroupMemoryRepository(BaseRepository[GroupMemory]):
    """管理 group_memories 表的数据访问层。"""

    def __init__(self) -> None:
        super().__init__(GroupMemory)

    async def lock_chat_for_write(self, session: AsyncSession, chat_id: int) -> None:
        """锁住目标群行以串行化并发写入，杜绝并发突破 5 条上限或写入重复条目。"""
        stmt = select(Chat.chat_id).where(Chat.chat_id == chat_id).with_for_update()
        await session.execute(stmt)

    async def list_active(
        self,
        session: AsyncSession,
        chat_id: int,
        *,
        limit: int = 50,
    ) -> list[GroupMemory]:
        stmt = (
            select(GroupMemory)
            .where(
                GroupMemory.chat_id == chat_id,
                GroupMemory.status == STATUS_ACTIVE,
            )
            .order_by(GroupMemory.updated_at.desc(), GroupMemory.id.desc())
            .limit(max(1, int(limit)))
        )
        res = await session.execute(stmt)
        scalars_obj = res.scalars()
        if inspect.iscoroutine(scalars_obj):
            scalars_obj.close()
            return []
        raw_all = scalars_obj.all()
        if inspect.iscoroutine(raw_all):
            raw_all.close()
            return []
        return list(raw_all) if isinstance(raw_all, (list, tuple)) else []

    async def get_by_id(
        self, session: AsyncSession, chat_id: int, memory_id: int
    ) -> GroupMemory | None:
        stmt = select(GroupMemory).where(
            GroupMemory.chat_id == chat_id,
            GroupMemory.id == memory_id,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def count_active(self, session: AsyncSession, chat_id: int) -> int:
        stmt = select(func.count(GroupMemory.id)).where(
            GroupMemory.chat_id == chat_id,
            GroupMemory.status == STATUS_ACTIVE,
        )
        return int((await session.execute(stmt)).scalar() or 0)

    async def create_memory(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        content: str,
        category: str = DEFAULT_GROUP_MEMORY_CATEGORY,
        created_by_user_id: int | None = None,
    ) -> GroupMemory:
        item = GroupMemory(
            chat_id=chat_id,
            category=category,
            content=content,
            created_by_user_id=created_by_user_id,
            status=STATUS_ACTIVE,
        )
        session.add(item)
        await session.flush()
        return item

    async def soft_delete(self, session: AsyncSession, chat_id: int, memory_id: int) -> bool:
        stmt = (
            update(GroupMemory)
            .where(
                GroupMemory.chat_id == chat_id,
                GroupMemory.id == memory_id,
                GroupMemory.status == STATUS_ACTIVE,
            )
            .values(status=STATUS_DELETED, updated_at=func.now())
        )
        res = await session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def clear_all(self, session: AsyncSession, chat_id: int) -> int:
        stmt = (
            update(GroupMemory)
            .where(
                GroupMemory.chat_id == chat_id,
                GroupMemory.status == STATUS_ACTIVE,
            )
            .values(status=STATUS_DELETED, updated_at=func.now())
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)


group_memory_repo = GroupMemoryRepository()
