"""全局运行期动态配置键值仓储。"""

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import SystemConfig
from src.db.repositories.base import BaseRepository


class SystemConfigRepository(BaseRepository[SystemConfig]):
    """管理 `system_configs` 全局配置键值对的持久层访问。"""

    def __init__(self) -> None:
        super().__init__(SystemConfig)

    async def get_all(self, session: AsyncSession) -> list[SystemConfig]:
        """读取全部已落库的全局配置项。"""
        stmt = select(SystemConfig).order_by(SystemConfig.key.asc())
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def upsert_value(
        self,
        session: AsyncSession,
        key: str,
        value: str | None,
        is_secret: bool = False,
    ) -> None:
        """幂等写入或更新单条全局配置。"""
        stmt = insert(SystemConfig).values(key=key, value=value, is_secret=is_secret)
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={
                "value": stmt.excluded.value,
                "is_secret": stmt.excluded.is_secret,
                "updated_at": func.now(),
            },
        )
        await session.execute(stmt)

    async def delete_key(self, session: AsyncSession, key: str) -> bool:
        """删除单条全局配置（用于恢复代码内置默认值）。"""
        stmt = delete(SystemConfig).where(SystemConfig.key == key)
        res = await session.execute(stmt)
        return bool(res.rowcount)


system_config_repo = SystemConfigRepository()
