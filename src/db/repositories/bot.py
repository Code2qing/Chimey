from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import BotAccount
from src.db.repositories.base import BaseRepository


class BotRepository(BaseRepository[BotAccount]):
    """Telegram 机器人账号持久层仓储"""

    def __init__(self) -> None:
        super().__init__(BotAccount)

    async def get_bot(self, session: AsyncSession, bot_id: int) -> BotAccount | None:
        """根据 bot_id 获取单个机器人记录"""
        stmt = (
            select(BotAccount)
            .where(BotAccount.bot_id == bot_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_default_bot(self, session: AsyncSession) -> BotAccount | None:
        """获取系统默认/主控机器人记录"""
        stmt = (
            select(BotAccount)
            .where(BotAccount.is_default.is_(True), BotAccount.is_active.is_(True))
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalars().first()

    async def list_active_bots(self, session: AsyncSession) -> list[BotAccount]:
        """获取所有处于激活运行状态的机器人列表"""
        stmt = (
            select(BotAccount)
            .where(BotAccount.is_active.is_(True))
            .order_by(BotAccount.created_at.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def list_all_bots(self, session: AsyncSession) -> list[BotAccount]:
        """获取系统中纳管的所有机器人列表"""
        stmt = (
            select(BotAccount)
            .order_by(BotAccount.created_at.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def upsert_bot(
        self,
        session: AsyncSession,
        bot_id: int,
        token_enc: str,
        username: str,
        display_name: str,
        is_active: bool = True,
        is_default: bool = False,
    ) -> None:
        """幂等新增或更新机器人账号资产"""
        stmt = insert(BotAccount).values(
            bot_id=bot_id,
            token_enc=token_enc,
            username=username,
            display_name=display_name,
            is_active=is_active,
            is_default=is_default,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["bot_id"],
            set_={
                "token_enc": stmt.excluded.token_enc,
                "username": stmt.excluded.username,
                "display_name": stmt.excluded.display_name,
                "is_active": stmt.excluded.is_active,
                "is_default": stmt.excluded.is_default,
            },
        )
        await session.execute(stmt)

    async def set_default_bot(self, session: AsyncSession, bot_id: int) -> None:
        """将指定 bot 设为主控默认机器，取消其他机器人的默认标记"""
        await session.execute(update(BotAccount).values(is_default=False))
        await session.execute(
            update(BotAccount).where(BotAccount.bot_id == bot_id).values(is_default=True)
        )

    async def set_bot_active(self, session: AsyncSession, bot_id: int, is_active: bool) -> None:
        """更新机器人的激活状态"""
        stmt = update(BotAccount).where(BotAccount.bot_id == bot_id).values(is_active=is_active)
        await session.execute(stmt)


bot_repo = BotRepository()
