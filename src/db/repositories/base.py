from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Base


class BaseRepository[ModelType: Base]:
    """通用数据库访问基类"""

    def __init__(self, model: type[ModelType]):
        self.model = model

    async def get_by_id(self, session: AsyncSession, id_val: Any) -> ModelType | None:
        return await session.get(self.model, id_val, populate_existing=True)

    async def delete_by_id(self, session: AsyncSession, id_val: Any) -> bool:
        stmt = delete(self.model).where(self.model.id == id_val)
        res = await session.execute(stmt)
        return (res.rowcount or 0) > 0

    async def list_all(
        self, session: AsyncSession, limit: int = 100, offset: int = 0
    ) -> list[ModelType]:
        stmt = (
            select(self.model)
            .limit(limit)
            .offset(offset)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())
