"""预设人设模板仓储。"""

from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.db.models import Chat, PersonaPreset, TTSVoice
from src.db.repositories.base import BaseRepository


def _preset_load_options():
    return (selectinload(PersonaPreset.tts_voice).selectinload(TTSVoice.provider),)


class PersonaPresetRepository(BaseRepository[PersonaPreset]):
    """预设人设模板 CRUD 与绑定群数统计仓储。"""

    def __init__(self) -> None:
        super().__init__(PersonaPreset)

    async def get_preset(self, session: AsyncSession, preset_id: int) -> PersonaPreset | None:
        """按主键查询单个预设人设（预加载关联默认音色）。"""
        stmt = (
            select(PersonaPreset)
            .options(*_preset_load_options())
            .where(PersonaPreset.id == preset_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_preset_by_name(self, session: AsyncSession, name: str) -> PersonaPreset | None:
        """按名称精确查询预设人设（用于重名校验）。"""
        stmt = (
            select(PersonaPreset)
            .where(PersonaPreset.name == name)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def list_presets(self, session: AsyncSession) -> list[PersonaPreset]:
        """查询全部预设人设（按创建时间升序、ID 升序）。"""
        stmt = (
            select(PersonaPreset)
            .order_by(PersonaPreset.created_at.asc(), PersonaPreset.id.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def list_presets_with_counts(
        self, session: AsyncSession
    ) -> list[tuple[PersonaPreset, int]]:
        """查询全部预设人设及其当前绑定的群组数量。"""
        stmt = (
            select(PersonaPreset, func.count(Chat.chat_id).label("chat_count"))
            .options(*_preset_load_options())
            .outerjoin(Chat, Chat.persona_preset_id == PersonaPreset.id)
            .group_by(PersonaPreset.id)
            .order_by(PersonaPreset.created_at.asc(), PersonaPreset.id.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return [(row[0], int(row[1] or 0)) for row in res.all()]

    async def count_bound_chats(self, session: AsyncSession, preset_id: int) -> int:
        """统计当前绑定到指定预设的群组数量。"""
        stmt = select(func.count(Chat.chat_id)).where(Chat.persona_preset_id == preset_id)
        return int((await session.execute(stmt)).scalar() or 0)

    async def create_preset(
        self,
        session: AsyncSession,
        name: str,
        prompt: str,
        description: str | None = None,
    ) -> PersonaPreset:
        """创建新的预设人设并刷新生成的主键。"""
        preset = PersonaPreset(name=name, description=description, prompt=prompt)
        session.add(preset)
        await session.flush()
        return preset

    async def update_preset(
        self,
        session: AsyncSession,
        preset_id: int,
        **kwargs: Any,
    ) -> PersonaPreset | None:
        """更新指定预设的名称、简介或提示词字段。"""
        preset = await self.get_preset(session, preset_id)
        if preset is None:
            return None
        allowed_fields = {"name", "description", "prompt", "tts_voice_id"}
        for key, value in kwargs.items():
            if key in allowed_fields:
                setattr(preset, key, value)
        await session.flush()
        return preset

    async def delete_preset(self, session: AsyncSession, preset_id: int) -> bool:
        """删除指定预设（关联群组由数据库外键 ON DELETE SET NULL 自动置空，不触发 ORM 全量加载）。"""
        stmt = delete(PersonaPreset).where(PersonaPreset.id == preset_id)
        res = await session.execute(stmt)
        return bool(res.rowcount)


persona_repo = PersonaPresetRepository()
