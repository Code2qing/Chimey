"""用户语义记忆、个人隐私开关与后台提炼游标仓储。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat, Message
from src.db.repositories.base import BaseRepository
from src.db.user_memory_constants import (
    CATEGORY_PRIORITY,
    SOURCE_EXPLICIT,
    SOURCE_INFERRED,
    STATUS_ACTIVE,
    STATUS_DELETED,
    STATUS_EXPIRED,
    STATUS_SUPERSEDED,
)
from src.db.user_memory_models import ChatMemoryCursor, UserMemory, UserMemorySetting


def _memory_sort_key(item: UserMemory) -> tuple[int, int, float, int]:
    """按显式优先 > 分类权重 > 更新时间降序 排序热记忆。"""
    source_rank = 0 if item.source_type == SOURCE_EXPLICIT else 1
    cat_rank = CATEGORY_PRIORITY.get(item.category, 9)
    ts = item.updated_at.timestamp() if isinstance(item.updated_at, datetime) else 0.0
    return (source_rank, cat_rank, -ts, -(item.id or 0))


def _eviction_sort_key(item: UserMemory) -> tuple[int, float, int]:
    """淘汰顺序：低优先分类优先、旧条目优先（仅用于 inferred 条目）。"""
    cat_rank = CATEGORY_PRIORITY.get(item.category, 9)
    ts = item.updated_at.timestamp() if isinstance(item.updated_at, datetime) else 0.0
    return (-cat_rank, ts, item.id or 0)


class UserMemoryRepository(BaseRepository[UserMemory]):
    """管理 user_memories、user_memory_settings 与 chat_memory_cursors。"""

    def __init__(self) -> None:
        super().__init__(UserMemory)

    async def lock_chat_for_write(self, session: AsyncSession, chat_id: int) -> None:
        """在事务内锁住 chats 对应群行，串行化并发写入，防止上限与去重竞态。"""
        stmt = select(Chat.chat_id).where(Chat.chat_id == chat_id).with_for_update()
        await session.execute(stmt)

    async def user_has_group_presence(
        self, session: AsyncSession, chat_id: int, user_id: int
    ) -> bool:
        """校验目标用户在本群发过言或已有记忆，防止跨群探测陌生用户元信息。"""
        msg_exists = select(exists().where(Message.chat_id == chat_id, Message.user_id == user_id))
        if bool((await session.execute(msg_exists)).scalar()):
            return True
        mem_exists = select(
            exists().where(UserMemory.chat_id == chat_id, UserMemory.user_id == user_id)
        )
        return bool((await session.execute(mem_exists)).scalar())

    async def get_by_id(
        self, session: AsyncSession, chat_id: int, memory_id: int
    ) -> UserMemory | None:
        stmt = select(UserMemory).where(
            UserMemory.chat_id == chat_id,
            UserMemory.id == memory_id,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def list_active_for_user(
        self,
        session: AsyncSession,
        chat_id: int,
        user_id: int,
        *,
        now: datetime | None = None,
    ) -> list[UserMemory]:
        """拉取某群内某用户的全部未过期活跃记忆并按优先级排序。"""
        ref_now = now or datetime.now(UTC)
        stmt = select(UserMemory).where(
            UserMemory.chat_id == chat_id,
            UserMemory.user_id == user_id,
            UserMemory.status == STATUS_ACTIVE,
            or_(UserMemory.expires_at.is_(None), UserMemory.expires_at > ref_now),
        )
        items = list((await session.execute(stmt)).scalars().all())
        items.sort(key=_memory_sort_key)
        return items

    async def list_active_for_users(
        self,
        session: AsyncSession,
        chat_id: int,
        user_ids: Sequence[int],
        *,
        now: datetime | None = None,
    ) -> dict[int, list[UserMemory]]:
        """批量拉取本群多个用户的未过期活跃记忆，按 user_id 分组并按优先级排序。"""
        unique_ids = sorted({int(uid) for uid in user_ids if isinstance(uid, int)})
        if not unique_ids:
            return {}
        ref_now = now or datetime.now(UTC)
        stmt = select(UserMemory).where(
            UserMemory.chat_id == chat_id,
            UserMemory.user_id.in_(unique_ids),
            UserMemory.status == STATUS_ACTIVE,
            or_(UserMemory.expires_at.is_(None), UserMemory.expires_at > ref_now),
        )
        rows = list((await session.execute(stmt)).scalars().all())
        grouped: dict[int, list[UserMemory]] = {uid: [] for uid in unique_ids}
        for row in rows:
            grouped.setdefault(int(row.user_id), []).append(row)
        for items in grouped.values():
            items.sort(key=_memory_sort_key)
        return grouped

    async def find_by_source_message(
        self,
        session: AsyncSession,
        chat_id: int,
        source_message_id: int,
        *,
        user_id: int | None = None,
    ) -> list[UserMemory]:
        """按 (chat_id, source_message_id) 查询已提取过的记忆（用于滑动窗口幂等防重）。"""
        conds = [
            UserMemory.chat_id == chat_id,
            UserMemory.source_message_id == source_message_id,
            UserMemory.status != STATUS_DELETED,
        ]
        if user_id is not None:
            conds.append(UserMemory.user_id == user_id)
        stmt = select(UserMemory).where(and_(*conds))
        return list((await session.execute(stmt)).scalars().all())

    async def create_memory(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        user_id: int,
        category: str,
        content: str,
        source_type: str,
        confidence: float = 1.0,
        source_message_id: int | None = None,
        source_message_time: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> UserMemory:
        """创建一条新的活跃用户记忆。"""
        now = datetime.now(UTC)
        mem = UserMemory(
            chat_id=chat_id,
            user_id=user_id,
            category=category,
            content=content,
            source_type=source_type,
            status=STATUS_ACTIVE,
            confidence=confidence,
            source_message_id=source_message_id,
            source_message_time=source_message_time,
            expires_at=expires_at,
            last_confirmed_at=now,
        )
        session.add(mem)
        await session.flush()
        return mem

    async def mark_status(
        self,
        session: AsyncSession,
        chat_id: int,
        memory_ids: Sequence[int],
        new_status: str,
    ) -> int:
        """批量更新指定记忆的状态（superseded / deleted / expired）。"""
        ids = [int(mid) for mid in memory_ids]
        if not ids:
            return 0
        stmt = (
            update(UserMemory)
            .where(UserMemory.chat_id == chat_id, UserMemory.id.in_(ids))
            .values(status=new_status, updated_at=func.now())
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)

    async def evict_overflow_inferred(
        self,
        session: AsyncSession,
        chat_id: int,
        user_id: int,
        max_items: int,
        *,
        exclude_memory_ids: Sequence[int] = (),
    ) -> int:
        """当活跃条数超上限时，仅淘汰最旧/低优先级的 inferred 条目，绝不淘汰 explicit 或刚写入条目。"""
        active = await self.list_active_for_user(session, chat_id, user_id)
        overflow = len(active) - max_items
        if overflow <= 0:
            return 0
        protected = {int(mid) for mid in exclude_memory_ids}
        inferred = [
            m
            for m in active
            if m.source_type == SOURCE_INFERRED and int(m.id) not in protected
        ]
        if not inferred:
            return 0
        inferred.sort(key=_eviction_sort_key)
        victim_ids = [int(m.id) for m in inferred[:overflow]]
        return await self.mark_status(session, chat_id, victim_ids, STATUS_SUPERSEDED)

    async def clear_user_memories(
        self,
        session: AsyncSession,
        chat_id: int,
        user_id: int,
    ) -> int:
        """软删除指定用户在本群的全部活跃记忆。"""
        stmt = (
            update(UserMemory)
            .where(
                UserMemory.chat_id == chat_id,
                UserMemory.user_id == user_id,
                UserMemory.status == STATUS_ACTIVE,
            )
            .values(status=STATUS_DELETED, updated_at=func.now())
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)

    async def clear_chat_inferred_memories(self, session: AsyncSession, chat_id: int) -> int:
        """软删除整群全部自动提炼（inferred）记忆，保留用户显式（explicit）记忆。"""
        stmt = (
            update(UserMemory)
            .where(
                UserMemory.chat_id == chat_id,
                UserMemory.source_type == SOURCE_INFERRED,
                UserMemory.status == STATUS_ACTIVE,
            )
            .values(status=STATUS_DELETED, updated_at=func.now())
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)

    async def expire_stale_memories(
        self, session: AsyncSession, *, now: datetime | None = None
    ) -> int:
        """批量将已过期的活跃短期记忆标记为 expired。"""
        ref_now = now or datetime.now(UTC)
        stmt = (
            update(UserMemory)
            .where(
                UserMemory.status == STATUS_ACTIVE,
                UserMemory.expires_at.is_not(None),
                UserMemory.expires_at <= ref_now,
            )
            .values(status=STATUS_EXPIRED, updated_at=func.now())
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)

    async def get_setting(
        self, session: AsyncSession, chat_id: int, user_id: int
    ) -> UserMemorySetting | None:
        stmt = select(UserMemorySetting).where(
            UserMemorySetting.chat_id == chat_id,
            UserMemorySetting.user_id == user_id,
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def get_settings_for_users(
        self, session: AsyncSession, chat_id: int, user_ids: Sequence[int]
    ) -> dict[int, UserMemorySetting]:
        unique_ids = sorted({int(uid) for uid in user_ids if isinstance(uid, int)})
        if not unique_ids:
            return {}
        stmt = select(UserMemorySetting).where(
            UserMemorySetting.chat_id == chat_id,
            UserMemorySetting.user_id.in_(unique_ids),
        )
        rows = (await session.execute(stmt)).scalars().all()
        return {int(r.user_id): r for r in rows}

    async def upsert_setting(
        self,
        session: AsyncSession,
        chat_id: int,
        user_id: int,
        *,
        memory_enabled: bool | None = None,
        auto_extract_enabled: bool | None = None,
    ) -> UserMemorySetting:
        existing = await self.get_setting(session, chat_id, user_id)
        next_mem = (
            bool(memory_enabled)
            if memory_enabled is not None
            else (bool(existing.memory_enabled) if existing else True)
        )
        next_auto = (
            bool(auto_extract_enabled)
            if auto_extract_enabled is not None
            else (bool(existing.auto_extract_enabled) if existing else True)
        )
        stmt = (
            insert(UserMemorySetting)
            .values(
                chat_id=chat_id,
                user_id=user_id,
                memory_enabled=next_mem,
                auto_extract_enabled=next_auto,
            )
            .on_conflict_do_update(
                index_elements=["chat_id", "user_id"],
                set_={
                    "memory_enabled": next_mem,
                    "auto_extract_enabled": next_auto,
                    "updated_at": func.now(),
                },
            )
            .returning(UserMemorySetting)
        )
        return (await session.execute(stmt)).scalar_one()

    async def get_cursor(
        self, session: AsyncSession, chat_id: int
    ) -> ChatMemoryCursor | None:
        return await session.get(ChatMemoryCursor, chat_id)

    async def upsert_cursor(
        self,
        session: AsyncSession,
        chat_id: int,
        *,
        last_processed_chunk_id: int,
        last_run_at: datetime | None,
        daily_extract_runs: int,
        daily_reset_date: str,
    ) -> ChatMemoryCursor:
        update_set: dict[str, Any] = {
            "last_processed_chunk_id": last_processed_chunk_id,
            "daily_extract_runs": daily_extract_runs,
            "daily_reset_date": daily_reset_date,
            "updated_at": func.now(),
        }
        if last_run_at is not None:
            update_set["last_run_at"] = last_run_at
        stmt = (
            insert(ChatMemoryCursor)
            .values(
                chat_id=chat_id,
                last_processed_chunk_id=last_processed_chunk_id,
                last_run_at=last_run_at,
                daily_extract_runs=daily_extract_runs,
                daily_reset_date=daily_reset_date,
            )
            .on_conflict_do_update(
                index_elements=["chat_id"],
                set_=update_set,
            )
            .returning(ChatMemoryCursor)
        )
        return (await session.execute(stmt)).scalar_one()

    async def get_chat_stats(
        self, session: AsyncSession, chat_id: int, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """汇总单群活跃用户记忆与后台提炼状态统计。"""
        ref_now = now or datetime.now(UTC)
        active_filter = and_(
            UserMemory.chat_id == chat_id,
            UserMemory.status == STATUS_ACTIVE,
            or_(UserMemory.expires_at.is_(None), UserMemory.expires_at > ref_now),
        )
        stmt = (
            select(
                func.count(func.distinct(UserMemory.user_id)),
                func.count(UserMemory.id),
                func.count(UserMemory.id).filter(UserMemory.source_type == SOURCE_EXPLICIT),
                func.count(UserMemory.id).filter(UserMemory.source_type == SOURCE_INFERRED),
            )
            .where(active_filter)
        )
        row = (await session.execute(stmt)).one()
        cursor = await self.get_cursor(session, chat_id)
        return {
            "user_count": int(row[0] or 0),
            "total_count": int(row[1] or 0),
            "explicit_count": int(row[2] or 0),
            "inferred_count": int(row[3] or 0),
            "last_run_at": cursor.last_run_at if cursor else None,
            "daily_extract_runs": int(cursor.daily_extract_runs) if cursor else 0,
            "daily_reset_date": cursor.daily_reset_date if cursor else None,
        }

    async def delete_user_all_physical(
        self, session: AsyncSession, chat_id: int, user_id: int
    ) -> int:
        """测试辅助：物理删除指定用户的记录。"""
        stmt = delete(UserMemory).where(
            UserMemory.chat_id == chat_id, UserMemory.user_id == user_id
        )
        res = await session.execute(stmt)
        return int(res.rowcount or 0)


user_memory_repo = UserMemoryRepository()
