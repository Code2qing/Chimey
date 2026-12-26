"""用户语义记忆与群公共常识核心业务服务（含双因素验真、时间守护、幂等与隐私护栏）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    GroupMemoryRepository,
    MessageRepository,
    UserMemoryRepository,
    UserRepository,
    group_memory_repo,
    user_memory_repo,
)
from src.db.repositories import message_repo as default_message_repo
from src.db.repositories import user_repo as default_user_repo
from src.db.user_memory_models import GroupMemory, UserMemory
from src.services.global_config import get_global_config
from src.services.user_memory.constants import (
    DEFAULT_STATUS_TTL_DAYS,
    MAX_EXPLICIT_WRITES_PER_TURN,
    MAX_INFERRED_WRITES_PER_TURN,
    MAX_STATUS_TTL_DAYS,
    MIN_STATUS_TTL_DAYS,
    REMOTE_HISTORY_STATUS_MAX_AGE_DAYS,
    SOURCE_EXPLICIT,
    SOURCE_INFERRED,
    STATUS_ACTIVE,
    STATUS_DELETED,
    STATUS_SUPERSEDED,
    mode_allows_implicit_capture,
    mode_is_enabled,
)
from src.services.user_memory.formatter import (
    load_hot_memory_blocks,
    load_proactive_memory_blocks,
)
from src.services.user_memory.guard import (
    normalize_for_dedup,
    validate_user_memory_payload,
)
from src.services.user_memory.readers import (
    add_group_memory_checked,
    read_user_memories_in_chat,
)
from src.services.user_memory.turn_context import TurnMemoryContext


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if not isinstance(dt, datetime):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class UserMemoryService:
    """用户语义记忆与群公共常识业务服务层。"""

    def __init__(
        self,
        um_repo: UserMemoryRepository = user_memory_repo,
        gm_repo: GroupMemoryRepository = group_memory_repo,
        m_repo: MessageRepository = default_message_repo,
        u_repo: UserRepository = default_user_repo,
    ) -> None:
        self.um_repo = um_repo
        self.gm_repo = gm_repo
        self.m_repo = m_repo
        self.u_repo = u_repo

    async def build_hot_memory_context(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        chat_memory_mode: str,
        timezone_str: str,
        sender: tuple[int, str] | None = None,
        quoted: tuple[int, str] | None = None,
        recent_context: Any = None,
        proactive_mode: bool = False,
    ) -> tuple[str | None, str | None]:
        """一次短只读会话内装配 (user_memory_block, group_memory_block)。"""
        return await load_hot_memory_blocks(
            session,
            um_repo=self.um_repo,
            gm_repo=self.gm_repo,
            chat_id=chat_id,
            chat_memory_mode=chat_memory_mode,
            timezone_str=timezone_str,
            sender=sender,
            quoted=quoted,
            recent_context=recent_context,
            proactive_mode=proactive_mode,
        )

    async def _resolve_inferred_evidence(
        self,
        session: AsyncSession,
        turn_ctx: TurnMemoryContext,
        claimed_user_id: int | None,
        source_message_id: int | None,
    ) -> tuple[int | None, datetime | None, str | None]:
        """校验隐式提炼的证据消息真身：source_message_id 必须已曝光、非 Bot、且作者 == claimed_user_id。"""
        if claimed_user_id is None or source_message_id is None:
            return None, None, "Implicit memory save requires both user_id and source_message_id."
        if source_message_id not in turn_ctx.observed_messages:
            return None, None, f"source_message_id {source_message_id} was not observed in this conversation."

        meta = turn_ctx.observed_messages[source_message_id]
        if "user_id" not in meta or meta.get("user_id") is None:
            db_meta = await self.m_repo.get_message_authorship(
                session, turn_ctx.chat_id, source_message_id
            )
            if db_meta is None:
                return None, None, f"Message {source_message_id} not found in this chat."
            meta = db_meta
            turn_ctx.observed_messages[source_message_id] = dict(db_meta)

        if meta.get("is_bot") or meta.get("is_self"):
            return None, None, "Rejected: cannot store user memory from bot messages."
        actual_uid = int(meta["user_id"])
        if actual_uid != int(claimed_user_id):
            return (
                None,
                None,
                f"Rejected: user_id {claimed_user_id} does not match author of message {source_message_id}.",
            )
        return actual_uid, _ensure_utc(meta.get("created_at")), None

    def _compute_expires_at(
        self,
        category: str,
        expires_in_days: int | None,
        ref_time: datetime,
    ) -> datetime | None:
        if category != "status":
            return None
        default_days = getattr(
            get_global_config(), "user_memory_status_ttl_days", DEFAULT_STATUS_TTL_DAYS
        )
        days = default_days if expires_in_days is None else int(expires_in_days)
        clamped = min(max(days, MIN_STATUS_TTL_DAYS), MAX_STATUS_TTL_DAYS)
        return ref_time + timedelta(days=clamped)

    async def _check_replace_target(
        self,
        session: AsyncSession,
        chat_id: int,
        target_user_id: int,
        replace_memory_id: int | None,
        trigger: str,
        new_source_time: datetime | None,
    ) -> tuple[UserMemory | None, str | None]:
        if replace_memory_id is None:
            return None, None
        existing = await self.um_repo.get_by_id(session, chat_id, replace_memory_id)
        if existing is None or existing.status != STATUS_ACTIVE or int(existing.user_id) != target_user_id:
            return None, None
        if trigger == SOURCE_INFERRED and existing.source_type == SOURCE_EXPLICIT:
            return None, "Rejected: implicit capture cannot overwrite an explicit user memory."
        if trigger == SOURCE_INFERRED:
            old_time = _ensure_utc(existing.source_message_time or existing.created_at)
            if new_source_time is not None and old_time is not None and new_source_time < old_time:
                return None, "Rejected: older historical message cannot overwrite a newer memory."
        return existing, None

    def _check_turn_write_gate(
        self, turn_ctx: TurnMemoryContext, trigger: str
    ) -> str | None:
        """检查当前问答轮次的模式、写入开关与频次上限。"""
        if not turn_ctx.allow_write or not mode_is_enabled(turn_ctx.chat_memory_mode):
            return "User memory saving is disabled in this context."
        if trigger == SOURCE_INFERRED:
            if not mode_allows_implicit_capture(turn_ctx.chat_memory_mode):
                return "Implicit memory capture is disabled for this group."
            if turn_ctx.inferred_writes >= MAX_INFERRED_WRITES_PER_TURN:
                return "Implicit memory write limit reached for this turn."
        elif turn_ctx.explicit_writes >= MAX_EXPLICIT_WRITES_PER_TURN:
            return "Explicit memory write limit reached for this turn."
        return None

    async def _check_dedup_and_privacy(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        target_uid: int,
        trigger: str,
        cleaned_content: str,
        source_message_id: int | None,
        replace_memory_id: int | None,
    ) -> dict[str, Any] | None:
        """校验目标用户隐私开关、消息级幂等防重与内容归一化去重；若需短路返回结果字典。"""
        setting = await self.um_repo.get_setting(session, chat_id, target_uid)
        if setting is not None and not setting.memory_enabled:
            return {"saved": False, "reason": "User has disabled memory in this group."}
        if trigger == SOURCE_INFERRED and setting is not None and not setting.auto_extract_enabled:
            return {"saved": False, "reason": "User has opted out of automatic memory capture."}

        norm_new = normalize_for_dedup(cleaned_content)
        if trigger == SOURCE_INFERRED and source_message_id is not None:
            same_msg = await self.um_repo.find_by_source_message(
                session, chat_id, source_message_id, user_id=target_uid
            )
            if any(normalize_for_dedup(m.content) == norm_new for m in same_msg):
                return {"saved": False, "status": "already_recorded"}

        existing_active = await self.um_repo.list_active_for_user(session, chat_id, target_uid)
        for item in existing_active:
            if replace_memory_id is not None and int(item.id) == replace_memory_id:
                continue
            if normalize_for_dedup(item.content) == norm_new:
                return {"saved": False, "status": "already_recorded", "memory_id": int(item.id)}
        return None

    async def _resolve_write_target(
        self,
        session: AsyncSession,
        turn_ctx: TurnMemoryContext,
        *,
        trigger: str,
        category: str,
        user_id: int | None,
        source_message_id: int | None,
        now: datetime,
    ) -> tuple[int | None, int | None, datetime | None, str | None]:
        """解析并校验写入目标 user_id、证据 message_id 与证据时间戳。"""
        if trigger == SOURCE_EXPLICIT:
            if turn_ctx.sender_user_id is None:
                return None, None, None, "Cannot resolve current speaker user_id."
            src_time = _ensure_utc(turn_ctx.current_message_time) or now
            return int(turn_ctx.sender_user_id), turn_ctx.current_message_id, src_time, None

        target_uid, src_time, ev_err = await self._resolve_inferred_evidence(
            session, turn_ctx, user_id, source_message_id
        )
        if ev_err or target_uid is None:
            return None, None, None, ev_err or "Evidence validation failed."
        if category == "status" and src_time is not None:
            if (now - src_time).days > REMOTE_HISTORY_STATUS_MAX_AGE_DAYS:
                return (
                    None,
                    None,
                    None,
                    "Rejected: historical messages older than 30 days cannot create short-term status memories.",
                )
        return target_uid, source_message_id, src_time, None

    async def save_memory_in_turn(
        self,
        session: AsyncSession,
        turn_ctx: TurnMemoryContext,
        *,
        content: str,
        category: str,
        trigger: str = SOURCE_EXPLICIT,
        user_id: int | None = None,
        source_message_id: int | None = None,
        replace_memory_id: int | None = None,
        expires_in_days: int | None = None,
    ) -> dict[str, Any]:
        """在对话内执行受控的用户记忆写入，完整贯彻所有安全、时间与隐私护栏。"""
        clean_trigger = SOURCE_INFERRED if str(trigger).strip().lower() == SOURCE_INFERRED else SOURCE_EXPLICIT
        gate_err = self._check_turn_write_gate(turn_ctx, clean_trigger)
        if gate_err:
            return {"saved": False, "reason": gate_err}

        cleaned, cat, val_err = validate_user_memory_payload(content, category)
        if val_err or cleaned is None or cat is None:
            return {"saved": False, "reason": val_err or "Invalid payload."}

        now = datetime.now(UTC)
        target_uid, src_msg_id, src_time, target_err = await self._resolve_write_target(
            session,
            turn_ctx,
            trigger=clean_trigger,
            category=cat,
            user_id=user_id,
            source_message_id=source_message_id,
            now=now,
        )
        if target_err or target_uid is None:
            return {"saved": False, "reason": target_err or "Invalid target."}

        if hasattr(self.um_repo, "lock_chat_for_write"):
            await self.um_repo.lock_chat_for_write(session, turn_ctx.chat_id)

        short_circuit = await self._check_dedup_and_privacy(
            session,
            chat_id=turn_ctx.chat_id,
            target_uid=target_uid,
            trigger=clean_trigger,
            cleaned_content=cleaned,
            source_message_id=src_msg_id,
            replace_memory_id=replace_memory_id,
        )
        if short_circuit is not None:
            return short_circuit

        old_target, rep_err = await self._check_replace_target(
            session, turn_ctx.chat_id, target_uid, replace_memory_id, clean_trigger, src_time
        )
        if rep_err:
            return {"saved": False, "reason": rep_err}

        return await self._persist_in_turn_memory(
            session,
            turn_ctx,
            target_uid=target_uid,
            cat=cat,
            cleaned=cleaned,
            trigger=clean_trigger,
            src_msg_id=src_msg_id,
            src_time=src_time or now,
            old_target=old_target,
            expires_in_days=expires_in_days,
        )

    async def _persist_in_turn_memory(
        self,
        session: AsyncSession,
        turn_ctx: TurnMemoryContext,
        *,
        target_uid: int,
        cat: str,
        cleaned: str,
        trigger: str,
        src_msg_id: int | None,
        src_time: datetime,
        old_target: UserMemory | None,
        expires_in_days: int | None,
    ) -> dict[str, Any]:
        """校验容量、按需替换旧条目、落库并更新轮次计数。"""
        now = datetime.now(UTC)
        expires_at = self._compute_expires_at(cat, expires_in_days, src_time)
        if expires_at is not None and expires_at <= now:
            return {
                "saved": False,
                "reason": "Rejected: computed expiration timestamp for status memory is already in the past.",
            }

        existing_active = await self.um_repo.list_active_for_user(session, turn_ctx.chat_id, target_uid)
        explicit_count = sum(1 for m in existing_active if m.source_type == SOURCE_EXPLICIT)
        if old_target is None and explicit_count >= turn_ctx.max_items:
            return {
                "saved": False,
                "reason": f"Memory limit ({turn_ctx.max_items}) reached with explicit items. Please delete old memories first.",
            }

        if old_target is not None:
            await self.um_repo.mark_status(session, turn_ctx.chat_id, [int(old_target.id)], STATUS_SUPERSEDED)

        created = await self.um_repo.create_memory(
            session,
            chat_id=turn_ctx.chat_id,
            user_id=target_uid,
            category=cat,
            content=cleaned,
            source_type=trigger,
            confidence=1.0 if trigger == SOURCE_EXPLICIT else 0.85,
            source_message_id=src_msg_id,
            source_message_time=src_time,
            expires_at=expires_at,
        )
        await self.um_repo.evict_overflow_inferred(
            session,
            turn_ctx.chat_id,
            target_uid,
            turn_ctx.max_items,
            exclude_memory_ids=[int(created.id)],
        )
        if trigger == SOURCE_EXPLICIT:
            turn_ctx.explicit_writes += 1
        else:
            turn_ctx.inferred_writes += 1

        return {
            "saved": True,
            "memory_id": int(created.id),
            "user_id": target_uid,
            "category": cat,
            "trigger": trigger,
            "replaced_memory_id": int(old_target.id) if old_target is not None else None,
        }

    async def delete_memory_in_turn(
        self,
        session: AsyncSession,
        turn_ctx: TurnMemoryContext,
        *,
        memory_id: int | None = None,
        keyword: str | None = None,
    ) -> dict[str, Any]:
        """仅允许当前发言人本人删除自己在本群的记忆。"""
        if not turn_ctx.allow_write or not mode_is_enabled(turn_ctx.chat_memory_mode):
            return {"deleted_count": 0, "reason": "User memory deletion is disabled in this context."}
        if turn_ctx.sender_user_id is None:
            return {"deleted_count": 0, "reason": "Cannot resolve current speaker user_id."}

        target_uid = int(turn_ctx.sender_user_id)
        if memory_id is not None:
            mem = await self.um_repo.get_by_id(session, turn_ctx.chat_id, memory_id)
            if mem is None or mem.status != STATUS_ACTIVE or int(mem.user_id) != target_uid:
                return {"deleted_count": 0, "reason": "Memory not found or does not belong to you."}
            await self.um_repo.mark_status(session, turn_ctx.chat_id, [int(mem.id)], STATUS_DELETED)
            return {"deleted_count": 1, "deleted_ids": [int(mem.id)]}

        clean_kw = (keyword or "").strip().lower()
        if not clean_kw:
            return {"deleted_count": 0, "reason": "Please provide memory_id or keyword."}
        active = await self.um_repo.list_active_for_user(session, turn_ctx.chat_id, target_uid)
        matched_ids = [int(m.id) for m in active if clean_kw in m.content.lower()]
        if not matched_ids:
            return {"deleted_count": 0, "reason": "No matching memory found."}
        await self.um_repo.mark_status(session, turn_ctx.chat_id, matched_ids, STATUS_DELETED)
        return {"deleted_count": len(matched_ids), "deleted_ids": matched_ids}

    async def get_user_memories_for_read(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        user_id: int | None = None,
        speaker_name: str | None = None,
    ) -> dict[str, Any]:
        """只读查询本群某位成员的活跃记忆（校验本群归属防跨群泄露，遵守隐私开关）。"""
        return await read_user_memories_in_chat(
            session,
            um_repo=self.um_repo,
            u_repo=self.u_repo,
            chat_id=chat_id,
            user_id=user_id,
            speaker_name=speaker_name,
        )

    async def add_group_memory(
        self,
        session: AsyncSession,
        *,
        chat_id: int,
        content: str,
        category: str = "context",
        created_by_user_id: int | None = None,
    ) -> tuple[GroupMemory | None, str | None]:
        return await add_group_memory_checked(
            session,
            gm_repo=self.gm_repo,
            chat_id=chat_id,
            content=content,
            category=category,
            created_by_user_id=created_by_user_id,
        )

    async def load_proactive_memory_blocks_in_session(
        self,
        session: AsyncSession,
        *,
        chat_record: Any,
        chat_id: int,
        target_user_id: int | None,
        target_speaker: str | None,
        timezone_str: str,
    ) -> tuple[str | None, str | None]:
        """在主动搭话已有短只读事务内加载目标用户 Top 5 记忆与群公共常识（零额外 DB 连接）。"""
        return await load_proactive_memory_blocks(
            session,
            um_repo=self.um_repo,
            gm_repo=self.gm_repo,
            chat_record=chat_record,
            chat_id=chat_id,
            target_user_id=target_user_id,
            target_speaker=target_speaker,
            timezone_str=timezone_str,
        )


user_memory_service = UserMemoryService()
