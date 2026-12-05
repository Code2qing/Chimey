"""TTS 供应商、音色注册表与全局/按群语音配置仓储。"""

import inspect
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.db.tts_models import ChatTTSConfig, TTSProvider, TTSVoice

GLOBAL_TTS_CHAT_ID = 0


def _voice_load_options():
    return (selectinload(TTSVoice.provider),)


def _config_load_options():
    return (selectinload(ChatTTSConfig.voice).selectinload(TTSVoice.provider),)


class TTSRepository:
    """管理 TTSProvider、TTSVoice 与 ChatTTSConfig 的数据访问层。"""

    async def list_providers(self, session: AsyncSession) -> list[TTSProvider]:
        stmt = (
            select(TTSProvider)
            .options(selectinload(TTSProvider.voices))
            .order_by(TTSProvider.id.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_provider(
        self, session: AsyncSession, provider_id: int
    ) -> TTSProvider | None:
        stmt = (
            select(TTSProvider)
            .options(selectinload(TTSProvider.voices))
            .where(TTSProvider.id == provider_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_provider_by_name(
        self, session: AsyncSession, name: str
    ) -> TTSProvider | None:
        stmt = (
            select(TTSProvider)
            .where(TTSProvider.name == name)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def create_provider(
        self,
        session: AsyncSession,
        name: str,
        api_base: str,
        api_key_enc: str,
        protocol: str = "openai_compat",
        extra_headers: dict[str, str] | None = None,
    ) -> TTSProvider:
        provider = TTSProvider(
            name=name.strip(),
            protocol=protocol.strip(),
            api_base=api_base.strip(),
            api_key_enc=api_key_enc,
            extra_headers=dict(extra_headers or {}),
        )
        session.add(provider)
        await session.flush()
        return provider

    async def update_provider(
        self, session: AsyncSession, provider_id: int, **kwargs: Any
    ) -> TTSProvider | None:
        provider = await self.get_provider(session, provider_id)
        if provider is None:
            return None
        allowed = {"name", "protocol", "api_base", "api_key_enc", "extra_headers"}
        for key, value in kwargs.items():
            if key not in allowed:
                continue
            if key in {"name", "protocol", "api_base"} and isinstance(value, str):
                value = value.strip()
            setattr(provider, key, value)
        await session.flush()
        return provider

    async def delete_provider(self, session: AsyncSession, provider_id: int) -> bool:
        stmt = delete(TTSProvider).where(TTSProvider.id == provider_id)
        res = await session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def list_voices(
        self, session: AsyncSession, provider_id: int | None = None
    ) -> list[TTSVoice]:
        stmt = (
            select(TTSVoice)
            .options(*_voice_load_options())
            .order_by(TTSVoice.provider_id.asc(), TTSVoice.id.asc())
            .execution_options(populate_existing=True)
        )
        if provider_id is not None:
            stmt = stmt.where(TTSVoice.provider_id == provider_id)
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_voice(self, session: AsyncSession, voice_id: int) -> TTSVoice | None:
        stmt = (
            select(TTSVoice)
            .options(*_voice_load_options())
            .where(TTSVoice.id == voice_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def create_voice(
        self,
        session: AsyncSession,
        provider_id: int,
        display_name: str,
        model_key: str,
        voice_id: str = "",
        emotion_syntax: str = "fish_s3",
        speed: float = 1.0,
        response_format: str = "opus",
        price_per_m_bytes: float = 0.0,
    ) -> TTSVoice:
        voice = TTSVoice(
            provider_id=provider_id,
            display_name=display_name.strip(),
            model_key=model_key.strip(),
            voice_id=voice_id.strip(),
            emotion_syntax=emotion_syntax.strip(),
            speed=float(speed),
            response_format=response_format.strip().lower(),
            price_per_m_bytes=float(price_per_m_bytes),
        )
        session.add(voice)
        await session.flush()
        return voice

    async def update_voice(
        self, session: AsyncSession, voice_db_id: int, **kwargs: Any
    ) -> TTSVoice | None:
        voice = await self.get_voice(session, voice_db_id)
        if voice is None:
            return None
        allowed = {
            "display_name",
            "model_key",
            "voice_id",
            "emotion_syntax",
            "speed",
            "response_format",
            "price_per_m_bytes",
        }
        for key, value in kwargs.items():
            if key not in allowed:
                continue
            if key in {"display_name", "model_key", "voice_id", "emotion_syntax"} and isinstance(value, str):
                value = value.strip()
            elif key == "response_format" and isinstance(value, str):
                value = value.strip().lower()
            setattr(voice, key, value)
        await session.flush()
        return voice

    async def delete_voice(self, session: AsyncSession, voice_db_id: int) -> bool:
        stmt = delete(TTSVoice).where(TTSVoice.id == voice_db_id)
        res = await session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def get_chat_config(
        self, session: AsyncSession, chat_id: int
    ) -> ChatTTSConfig | None:
        stmt = (
            select(ChatTTSConfig)
            .options(*_config_load_options())
            .where(ChatTTSConfig.chat_id == chat_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        val = res.scalar_one_or_none()
        if inspect.isawaitable(val):
            val.close()
            return None
        return val if isinstance(val, ChatTTSConfig) else None

    async def upsert_chat_config(
        self, session: AsyncSession, chat_id: int, **kwargs: Any
    ) -> ChatTTSConfig:
        """幂等创建或更新全局 (chat_id=0) 或群级 TTS 配置。"""
        allowed = {"enabled", "voice_id", "auto_max_chars", "explicit_max_chars"}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        values: dict[str, Any] = {"chat_id": chat_id, **updates}
        stmt = insert(ChatTTSConfig).values(**values)
        set_dict = {k: getattr(stmt.excluded, k) for k in updates} if updates else {"chat_id": chat_id}
        stmt = stmt.on_conflict_do_update(index_elements=["chat_id"], set_=set_dict)
        await session.execute(stmt)
        await session.flush()
        cfg = await self.get_chat_config(session, chat_id)
        if cfg is None:
            raise RuntimeError(f"ChatTTSConfig upsert failed for chat_id={chat_id}")
        return cfg

    async def get_effective_configs(
        self, session: AsyncSession, chat_id: int
    ) -> tuple[ChatTTSConfig | None, ChatTTSConfig | None]:
        """一次短查询返回 (global_cfg, chat_cfg)。"""
        ids = [GLOBAL_TTS_CHAT_ID] if chat_id == GLOBAL_TTS_CHAT_ID else [GLOBAL_TTS_CHAT_ID, chat_id]
        stmt = (
            select(ChatTTSConfig)
            .options(*_config_load_options())
            .where(ChatTTSConfig.chat_id.in_(ids))
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        scalars = res.scalars()
        if inspect.isawaitable(scalars):
            scalars.close()
            return None, None
        raw_rows = scalars.all()
        if inspect.isawaitable(raw_rows):
            raw_rows.close()
            return None, None
        rows = list(raw_rows)
        by_id = {row.chat_id: row for row in rows if isinstance(row, ChatTTSConfig)}
        return by_id.get(GLOBAL_TTS_CHAT_ID), by_id.get(chat_id)


tts_repo = TTSRepository()
