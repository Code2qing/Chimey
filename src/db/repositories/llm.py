"""LLM 供应商、模型注册表、角色槽位绑定与 Token 消耗账本仓储。"""

import inspect
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.db.models import ChatLLMConfig, LLMModel, LLMProvider, LLMUsageLog
from src.utils.timezone import get_chat_today_start

GLOBAL_CONFIG_CHAT_ID = 0


def _binding_load_options():
    """构建 ChatLLMConfig 关联模型及供应商的预加载选项"""
    return (
        selectinload(ChatLLMConfig.main_model).selectinload(LLMModel.provider),
        selectinload(ChatLLMConfig.scorer_model).selectinload(LLMModel.provider),
        selectinload(ChatLLMConfig.vision_model).selectinload(LLMModel.provider),
        selectinload(ChatLLMConfig.memory_model).selectinload(LLMModel.provider),
    )


class LLMRepository:
    """管理 LLMProvider、LLMModel、ChatLLMConfig 与 LLMUsageLog 的数据访问层"""

    async def list_providers(self, session: AsyncSession) -> list[LLMProvider]:
        stmt = (
            select(LLMProvider)
            .options(selectinload(LLMProvider.models))
            .order_by(LLMProvider.id.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_provider(
        self, session: AsyncSession, provider_id: int
    ) -> LLMProvider | None:
        stmt = (
            select(LLMProvider)
            .options(selectinload(LLMProvider.models))
            .where(LLMProvider.id == provider_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_provider_by_name(
        self, session: AsyncSession, name: str
    ) -> LLMProvider | None:
        stmt = (
            select(LLMProvider)
            .where(LLMProvider.name == name)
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
    ) -> LLMProvider:
        provider = LLMProvider(
            name=name.strip(),
            protocol=(protocol or "openai_compat").strip() or "openai_compat",
            api_base=api_base.strip(),
            api_key_enc=api_key_enc,
        )
        session.add(provider)
        await session.flush()
        return provider

    async def update_provider(
        self, session: AsyncSession, provider_id: int, **kwargs: Any
    ) -> LLMProvider | None:
        provider = await self.get_provider(session, provider_id)
        if provider is None:
            return None
        for k, v in kwargs.items():
            if hasattr(provider, k):
                setattr(provider, k, v)
        await session.flush()
        return provider

    async def delete_provider(self, session: AsyncSession, provider_id: int) -> bool:
        stmt = delete(LLMProvider).where(LLMProvider.id == provider_id)
        res = await session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def list_models(
        self, session: AsyncSession, provider_id: int | None = None
    ) -> list[LLMModel]:
        stmt = (
            select(LLMModel)
            .options(selectinload(LLMModel.provider))
            .order_by(LLMModel.provider_id.asc(), LLMModel.id.asc())
            .execution_options(populate_existing=True)
        )
        if provider_id is not None:
            stmt = stmt.where(LLMModel.provider_id == provider_id)
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def get_model(self, session: AsyncSession, model_id: int) -> LLMModel | None:
        stmt = (
            select(LLMModel)
            .options(selectinload(LLMModel.provider))
            .where(LLMModel.id == model_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def create_model(
        self,
        session: AsyncSession,
        provider_id: int,
        model_key: str,
        display_name: str | None = None,
        supports_vision: bool = False,
        supports_reasoning: bool = False,
        input_price_per_m: float = 0.0,
        cached_input_price_per_m: float | None = None,
        output_price_per_m: float = 0.0,
    ) -> LLMModel:
        clean_key = model_key.strip()
        model = LLMModel(
            provider_id=provider_id,
            model_key=clean_key,
            display_name=(display_name or "").strip() or clean_key,
            supports_vision=bool(supports_vision),
            supports_reasoning=bool(supports_reasoning),
            input_price_per_m=float(input_price_per_m or 0.0),
            cached_input_price_per_m=(
                float(cached_input_price_per_m)
                if cached_input_price_per_m is not None
                else None
            ),
            output_price_per_m=float(output_price_per_m or 0.0),
        )
        session.add(model)
        await session.flush()
        return model

    async def update_model(
        self, session: AsyncSession, model_id: int, **kwargs: Any
    ) -> LLMModel | None:
        model = await self.get_model(session, model_id)
        if model is None:
            return None
        for k, v in kwargs.items():
            if hasattr(model, k):
                setattr(model, k, v)
        await session.flush()
        return model

    async def delete_model(self, session: AsyncSession, model_id: int) -> bool:
        stmt = delete(LLMModel).where(LLMModel.id == model_id)
        res = await session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def get_binding(
        self, session: AsyncSession, chat_id: int
    ) -> ChatLLMConfig | None:
        stmt = (
            select(ChatLLMConfig)
            .options(*_binding_load_options())
            .where(ChatLLMConfig.chat_id == chat_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_chat_and_global_bindings(
        self, session: AsyncSession, chat_id: int
    ) -> tuple[ChatLLMConfig | None, ChatLLMConfig | None]:
        """单次查询获取指定群与全局默认 (chat_id=0) 的角色槽位绑定"""
        ids = {GLOBAL_CONFIG_CHAT_ID, chat_id}
        stmt = (
            select(ChatLLMConfig)
            .options(*_binding_load_options())
            .where(ChatLLMConfig.chat_id.in_(ids))
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        rows = {r.chat_id: r for r in res.scalars().all()}
        return rows.get(chat_id), rows.get(GLOBAL_CONFIG_CHAT_ID)

    async def upsert_binding(
        self, session: AsyncSession, chat_id: int, **kwargs: Any
    ) -> ChatLLMConfig:
        allowed = {
            "main_model_id",
            "main_reasoning_effort",
            "scorer_model_id",
            "scorer_reasoning_effort",
            "vision_model_id",
            "memory_model_id",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed}
        stmt = (
            insert(ChatLLMConfig)
            .values(chat_id=chat_id, **filtered)
            .on_conflict_do_update(
                index_elements=["chat_id"],
                set_=filtered if filtered else {"chat_id": chat_id},
            )
            .returning(ChatLLMConfig)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        row = res.scalar_one()
        for k, v in filtered.items():
            setattr(row, k, v)
        return row

    async def delete_binding(self, session: AsyncSession, chat_id: int) -> bool:
        stmt = delete(ChatLLMConfig).where(ChatLLMConfig.chat_id == chat_id)
        res = await session.execute(stmt)
        return bool(res.rowcount and res.rowcount > 0)

    async def record_usage(
        self,
        session: AsyncSession,
        chat_id: int,
        scene: str,
        provider_name: str,
        model_key: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        credits_cost: float,
        counts_toward_quota: bool = True,
        user_id: int | None = None,
        message_id: int | None = None,
    ) -> LLMUsageLog:
        """持久化单笔 LLM Token 消耗与积分流水"""
        safe_prompt = max(0, int(prompt_tokens or 0))
        safe_cached = min(max(0, int(cached_tokens or 0)), safe_prompt)
        log = LLMUsageLog(
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
            scene=scene,
            counts_toward_quota=counts_toward_quota,
            provider_name=provider_name or "default",
            model_key=model_key or "unknown",
            prompt_tokens=safe_prompt,
            cached_tokens=safe_cached,
            completion_tokens=max(0, int(completion_tokens or 0)),
            credits_cost=max(0.0, float(credits_cost or 0.0)),
        )
        session.add(log)
        await session.flush()
        return log

    async def get_daily_quota_used(
        self,
        session: AsyncSession,
        chat_id: int,
        timezone_str: str = "Asia/Shanghai",
        now: datetime | None = None,
    ) -> float:
        """查询该群在本地时区今日 00:00:00 以来已消耗的限额积分总和"""
        today_start = get_chat_today_start(timezone_str, now=now)
        stmt = select(func.coalesce(func.sum(LLMUsageLog.credits_cost), 0.0)).where(
            LLMUsageLog.chat_id == chat_id,
            LLMUsageLog.counts_toward_quota.is_(True),
            LLMUsageLog.created_at >= today_start,
        )
        res = await session.execute(stmt)
        val = res.scalar()
        if inspect.iscoroutine(val):
            val.close()
            return 0.0
        if isinstance(val, (int, float)):
            return float(val)
        return 0.0


llm_repo = LLMRepository()
