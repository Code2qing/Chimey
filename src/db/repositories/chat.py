from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.db.models import Chat, ChatLLMConfig, DialogueChunk, Message, PersonaPreset, TTSVoice
from src.db.repositories.base import BaseRepository
from src.db.repositories.chat_stats import (
    fetch_chat_activity_probes,
    fetch_table_chat_stats,
    get_fast_chat_message_counts,
    resolve_batch_chat_estimate,
)
from src.db.repositories.llm import _binding_load_options


class ChatRepository(BaseRepository[Chat]):
    """群组配置与元数据仓储"""

    def __init__(self):
        super().__init__(Chat)

    async def get_chat(self, session: AsyncSession, chat_id: int) -> Chat | None:
        """根据 chat_id 获取群组记录（预加载关联预设人设及其默认 TTS 音色与供应商）"""
        stmt = (
            select(Chat)
            .options(
                selectinload(Chat.persona_preset)
                .selectinload(PersonaPreset.tts_voice)
                .selectinload(TTSVoice.provider)
            )
            .where(Chat.chat_id == chat_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_chat_metadata(
        self, session: AsyncSession, chat_id: int
    ) -> tuple[int, str, str] | None:
        """轻量查询群组基础元信息 (chat_id, title, timezone)，不预加载人设/TTS 关联。"""
        stmt = select(Chat.chat_id, Chat.title, Chat.timezone).where(Chat.chat_id == chat_id)
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return int(row.chat_id), str(row.title or ""), str(row.timezone or "Asia/Shanghai")

    async def upsert_chat(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str | None = None,
        **kwargs: Any,
    ) -> None:
        """单条幂等维护群组记录：

        - 若群组尚不存在且未传 title，回退为默认占位符 "Telegram Group"；
        - 若群组已存在且本次 title 为空或默认占位符 "Telegram Group"，冲突更新时自动保留原有真实群标题，彻底防止真实群名被洗掉！
        """
        initial_title = title if (title and title.strip()) else "Telegram Group"
        values: dict[str, Any] = {"chat_id": chat_id, "title": initial_title, **kwargs}
        stmt = insert(Chat).values(**values)

        # 构造更新字段映射
        update_dict: dict[str, Any] = {}
        for k in values:
            if k == "chat_id":
                continue
            if k == "title":
                # 只有当显式传入了非默认的有效标题时才更新 title；若传入的是默认值 "Telegram Group" 或空，则保留已有 title
                if title and title.strip() and title.strip() != "Telegram Group":
                    update_dict["title"] = stmt.excluded.title
            else:
                update_dict[k] = stmt.excluded[k]

        stmt = stmt.on_conflict_do_update(
            index_elements=["chat_id"],
            set_=update_dict if update_dict else {"chat_id": chat_id},
        )
        await session.execute(stmt)

    async def upsert_chats_batch(
        self,
        session: AsyncSession,
        chat_values: list[dict[str, Any]],
    ) -> None:
        """批量幂等维护群组记录（来自真实群消息摄入流，拥有真实有效群标题）"""
        if not chat_values:
            return
        stmt = insert(Chat).values(chat_values)
        has_bot_id = any("bot_id" in v for v in chat_values)
        set_dict: dict[str, Any] = {"title": stmt.excluded.title}
        if has_bot_id:
            set_dict["bot_id"] = func.coalesce(Chat.bot_id, stmt.excluded.bot_id)
        stmt = stmt.on_conflict_do_update(
            index_elements=["chat_id"],
            set_=set_dict,
        )
        await session.execute(stmt)

    async def update_timezone(
        self,
        session: AsyncSession,
        chat_id: int,
        timezone: str,
        title: str | None = None,
    ) -> None:
        """更新群组时区"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, timezone=timezone)

    async def update_language(
        self,
        session: AsyncSession,
        chat_id: int,
        language: str | None,
        title: str | None = None,
    ) -> None:
        """更新群组界面与交互语言覆写（None 表示跟随全局配置）"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, language=language)

    async def update_system_prompt(
        self,
        session: AsyncSession,
        chat_id: int,
        system_prompt: str | None,
        title: str | None = None,
    ) -> None:
        """更新或清除群组自定义人设提示词（同时清除预设人设绑定，保证互斥）"""
        await self.upsert_chat(
            session,
            chat_id=chat_id,
            title=title,
            system_prompt=system_prompt,
            persona_preset_id=None,
        )

    async def update_persona_preset(
        self,
        session: AsyncSession,
        chat_id: int,
        persona_preset_id: int | None,
        title: str | None = None,
    ) -> None:
        """为群组指定预设人设或恢复系统默认（超管操作：有意绕过群内锁并清空手动自定义人设，保证互斥）。"""
        await self.upsert_chat(
            session,
            chat_id=chat_id,
            title=title,
            system_prompt=None,
            persona_preset_id=persona_preset_id,
        )

    async def update_persona_preset_if_unlocked(
        self,
        session: AsyncSession,
        chat_id: int,
        persona_preset_id: int | None,
        title: str | None = None,
    ) -> bool:
        """群内 /persona 原子条件更新：仅当群组已激活且未被手动自定义人设锁定时更新，防 TOCTOU 覆盖。"""
        values: dict[str, Any] = {
            "system_prompt": None,
            "persona_preset_id": persona_preset_id,
        }
        if title and title.strip() and title.strip() != "Telegram Group":
            values["title"] = title.strip()
        stmt = (
            update(Chat)
            .where(
                Chat.chat_id == chat_id,
                Chat.is_active.is_(True),
                or_(
                    Chat.system_prompt.is_(None),
                    func.btrim(Chat.system_prompt, " \t\n\r") == "",
                ),
            )
            .values(**values)
        )
        res = await session.execute(stmt)
        return bool(res.rowcount)

    async def update_ingestion_source(
        self,
        session: AsyncSession,
        chat_id: int,
        source: str,
        title: str | None = None,
    ) -> None:
        """更新群组消息导入通道 (bot 或 userbot)"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, ingestion_source=source)

    async def update_is_active(
        self,
        session: AsyncSession,
        chat_id: int,
        is_active: bool,
        title: str | None = None,
    ) -> None:
        """更新群组是否激活状态"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, is_active=is_active)

    async def update_proactive_enabled(
        self,
        session: AsyncSession,
        chat_id: int,
        enabled: bool,
        title: str | None = None,
    ) -> None:
        """更新群组是否开启 AI 自助加入群聊讨论"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, proactive_enabled=enabled)

    async def update_proactive_config(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str | None = None,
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
            "proactive_velocity_window_seconds",
            "proactive_velocity_msg_threshold",
            "proactive_velocity_user_threshold",
            "proactive_utility_delay_seconds",
            "proactive_banter_delay_seconds",
            "proactive_quiet_hours",
            "proactive_negative_feedback_count",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered:
            return
        await self.upsert_chat(session, chat_id=chat_id, title=title, **filtered)

    async def update_agent_flow_control(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str | None = None,
        **kwargs: Any,
    ) -> None:
        """更新群组 Agent 问答流控配置 (并发、每日限额、个人窗口与按群最大迭代轮数)，安全保留已有有效标题"""
        allowed_keys = {
            "agent_max_concurrency",
            "agent_daily_limit",
            "agent_daily_question_limit",
            "agent_user_rate_limit_count",
            "agent_user_rate_limit_window",
            "agent_max_iterations",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed_keys}
        if not filtered:
            return
        await self.upsert_chat(session, chat_id=chat_id, title=title, **filtered)

    async def increment_negative_feedback(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str | None = None,
    ) -> int:
        """自增负反馈计数器并返回最新值，安全保留已有有效标题"""
        chat = await self.get_chat(session, chat_id)
        current = chat.proactive_negative_feedback_count if chat else 0
        new_count = current + 1
        await self.upsert_chat(
            session,
            chat_id=chat_id,
            title=title,
            proactive_negative_feedback_count=new_count,
        )
        return new_count

    async def reset_negative_feedback(
        self,
        session: AsyncSession,
        chat_id: int,
        title: str | None = None,
    ) -> None:
        """重置负反馈计数器，安全保留已有有效标题"""
        await self.upsert_chat(
            session,
            chat_id=chat_id,
            title=title,
            proactive_negative_feedback_count=0,
        )

    async def list_all_chats(self, session: AsyncSession) -> list[Chat]:
        """获取所有群组列表（按更新时间降序，预加载关联预设人设）"""
        stmt = (
            select(Chat)
            .options(selectinload(Chat.persona_preset))
            .order_by(Chat.updated_at.desc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def list_chats_with_activity(
        self,
        session: AsyncSession,
        *,
        allowed_chat_ids: frozenset[int] | None = None,
        keyword: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        """列出群组及其活跃度摘要（索引探测最新消息时间 + pg_stats 零表扫描行数估算）。"""
        stmt = select(Chat)
        if allowed_chat_ids is not None:
            if not allowed_chat_ids:
                return []
            stmt = stmt.where(Chat.chat_id.in_(allowed_chat_ids))
        if active_only:
            stmt = stmt.where(Chat.is_active.is_(True))
        clean_kw = keyword.strip() if keyword else ""
        if clean_kw:
            escaped = clean_kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(Chat.title.ilike(f"%{escaped}%", escape="\\"))

        chats = list((await session.execute(stmt)).scalars().all())
        if not chats:
            return []

        chat_ids = [c.chat_id for c in chats]
        probes = await fetch_chat_activity_probes(session, chat_ids)
        stats_map = await fetch_table_chat_stats(session)
        msg_stats = stats_map.get("messages")
        chunk_stats = stats_map.get("dialogue_chunks")

        items = []
        for chat in chats:
            probe = probes.get(chat.chat_id)
            latest_at = probe.latest_message_at if probe else None
            has_chunks = probe.has_chunks if probe else False
            items.append(
                {
                    "chat": chat,
                    "latest_message_at": latest_at,
                    "estimated_message_count": resolve_batch_chat_estimate(
                        msg_stats, chat.chat_id, has_records=latest_at is not None
                    ),
                    "estimated_chunk_count": resolve_batch_chat_estimate(
                        chunk_stats, chat.chat_id, has_records=has_chunks
                    ),
                }
            )
        items.sort(
            key=lambda item: (
                item["latest_message_at"] is not None,
                item["latest_message_at"].timestamp() if item["latest_message_at"] else 0.0,
                item["chat"].updated_at.timestamp() if item["chat"].updated_at else 0.0,
            ),
            reverse=True,
        )
        return items

    async def get_chat_message_counts(
        self,
        session: AsyncSession,
        chat_id: int,
        *,
        prefer_estimate: bool = False,
    ) -> dict[str, Any]:
        """查群记忆统计：prefer_estimate=True 时大群走 pg_stats 毫秒级估算，小群回退精确 COUNT。"""
        if prefer_estimate:
            return await get_fast_chat_message_counts(session, chat_id)

        msg_stmt = select(func.count(Message.id)).where(Message.chat_id == chat_id)
        msg_count = (await session.execute(msg_stmt)).scalar() or 0

        chunk_stmt = select(func.count(DialogueChunk.id)).where(DialogueChunk.chat_id == chat_id)
        chunk_count = (await session.execute(chunk_stmt)).scalar() or 0

        return {"message_count": msg_count, "chunk_count": chunk_count}

    async def get_chat_stats(
        self,
        session: AsyncSession,
        chat_id: int,
    ) -> dict[str, Any]:
        """获取本群配置与统计数据"""
        chat = await self.get_chat(session, chat_id)
        counts = await self.get_chat_message_counts(session, chat_id)
        return {"chat": chat, **counts}

    async def get_llm_config(self, session: AsyncSession, chat_id: int) -> ChatLLMConfig | None:
        """获取按群 LLM 配置（预加载关联模型与供应商）"""
        stmt = (
            select(ChatLLMConfig)
            .options(*_binding_load_options())
            .where(ChatLLMConfig.chat_id == chat_id)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def upsert_llm_config(
        self, session: AsyncSession, chat_id: int, **kwargs: Any
    ) -> ChatLLMConfig:
        """新增或全量更新按群 LLM 配置（调用方保证字段完整性）"""
        stmt = (
            insert(ChatLLMConfig)
            .values(chat_id=chat_id, **kwargs)
            .on_conflict_do_update(
                index_elements=["chat_id"],
                set_={k: v for k, v in kwargs.items()},
            )
            .returning(ChatLLMConfig)
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return res.scalar_one()

    async def delete_llm_config(self, session: AsyncSession, chat_id: int) -> bool:
        """删除按群 LLM 配置，恢复全局默认；返回是否确实删掉了一行"""
        cfg = await self.get_llm_config(session, chat_id)
        if cfg is None:
            return False
        await session.delete(cfg)
        return True

    async def update_bot_id(
        self,
        session: AsyncSession,
        chat_id: int,
        bot_id: int | None,
        title: str | None = None,
    ) -> None:
        """更新群组归属的主服务 Bot ID"""
        await self.upsert_chat(session, chat_id=chat_id, title=title, bot_id=bot_id)

    async def list_chats_by_bot(self, session: AsyncSession, bot_id: int) -> list[Chat]:
        """查询指定 Bot 负责托管的所有群组"""
        stmt = (
            select(Chat)
            .where(Chat.bot_id == bot_id)
            .order_by(Chat.created_at.asc())
            .execution_options(populate_existing=True)
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def update_user_memory_config(
        self,
        session: AsyncSession,
        chat_id: int,
        *,
        title: str | None = None,
        **kwargs: Any,
    ) -> None:
        """更新单群用户记忆模式、每人条数上限或每日后台提炼批次上限。"""
        allowed = {
            "user_memory_mode",
            "user_memory_max_items",
            "user_memory_daily_extract_limit",
        }
        filtered = {k: v for k, v in kwargs.items() if k in allowed}
        if not filtered:
            return
        await self.upsert_chat(session, chat_id=chat_id, title=title, **filtered)

    async def list_auto_background_memory_chats(self, session: AsyncSession) -> list[Chat]:
        """查询所有已激活且开启 auto_background 后台记忆提炼的群组。"""
        stmt = (
            select(Chat)
            .where(Chat.is_active.is_(True), Chat.user_memory_mode == "auto_background")
            .order_by(Chat.chat_id.asc())
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())
