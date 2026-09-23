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

    async def update_proactive_enabled(
        self,
        session: AsyncSession,
        chat_id: int,
        enabled: bool,
        title: str = "Telegram Group",
    ) -> None:
        """更新群组是否开启 AI 自助加入群聊讨论"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, proactive_enabled=enabled)

    async def update_proactive_config(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str = "Telegram Group",
        **kwargs: Any,
    ) -> None:
        """更新群组 AI 自助讨论详细配置 (proactive_mode, proactive_cooldown_utility, etc.)，安全保留已有有效标题"""
        allowed_keys = {
            "proactive_enabled",
            "proactive_mode",
            "proactive_cooldown_utility",
            "proactive_cooldown_banter",
            "proactive_min_message_gap",
            "proactive_max_daily_banter",
            "proactive_quiet_hours",
            "proactive_negative_feedback_count",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered:
            return

        # 优先读取已有群组信息，若存在真实标题则使用原有标题，防止被默认字面量覆盖
        existing = await self.get_chat(session, chat_id)
        effective_title = existing.title if (existing and existing.title) else title
        await self.upsert_chat(session, chat_id=chat_id, title=effective_title, **filtered)

    async def increment_negative_feedback(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str = "Telegram Group",
    ) -> int:
        """自增负反馈计数器并返回最新值，安全保留已有有效标题"""
        chat = await self.get_chat(session, chat_id)
        current = chat.proactive_negative_feedback_count if chat else 0
        new_count = current + 1
        effective_title = chat.title if (chat and chat.title) else title
        await self.upsert_chat(
            session,
            chat_id=chat_id,
            title=effective_title,
            proactive_negative_feedback_count=new_count,
        )
        return new_count

    async def reset_negative_feedback(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str = "Telegram Group",
    ) -> None:
        """重置负反馈计数器，安全保留已有有效标题"""
        chat = await self.get_chat(session, chat_id)
        effective_title = chat.title if (chat and chat.title) else title
        await self.upsert_chat(
            session,
            chat_id=chat_id,
            title=effective_title,
            proactive_negative_feedback_count=0,
        )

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
