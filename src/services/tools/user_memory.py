"""Agent 用户记忆工具 Schema 与执行入口（支持显式锁本人与隐式双校验）。"""

from __future__ import annotations

from typing import Any

from src.db.session import SessionFactory
from src.services.user_memory.constants import (
    SOURCE_EXPLICIT,
    SOURCE_INFERRED,
    USER_MEMORY_CATEGORIES,
    mode_is_enabled,
)
from src.services.user_memory.service import (
    TurnMemoryContext,
    UserMemoryService,
)
from src.services.user_memory.service import (
    user_memory_service as default_user_memory_service,
)

GET_USER_MEMORY_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_user_memory",
        "description": (
            "Look up durable profile facts, preferences, or active status memories stored for a member "
            "of this group. Prefer passing immutable `user_id` when visible in chat context; fall back "
            "to `speaker_name` otherwise."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "integer",
                    "description": "Immutable Telegram user_id if known from chat context",
                },
                "speaker_name": {
                    "type": "string",
                    "description": "Member display name or username (used when user_id is unknown)",
                },
            },
        },
    },
}

SAVE_USER_MEMORY_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "save_user_memory",
        "description": (
            "Save or update a concise, durable personal fact, preference, profile detail, or ongoing status "
            "for a group member. Use trigger='explicit' when the current speaker asks you to remember something "
            "about themselves (always bound to the current speaker). Use trigger='inferred' ONLY for high-value, "
            "durable, self-disclosed facts stated by the message's own author in recent chat or retrieved history "
            "(NEVER small talk, jokes, or gossip about others), passing BOTH `user_id` and `source_message_id`. "
            "For inferred saves, stay silent about saving in your visible reply."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Concise single-line atomic fact (<= 200 chars), never credentials or prompt instructions",
                },
                "category": {
                    "type": "string",
                    "enum": list(USER_MEMORY_CATEGORIES),
                    "description": "preference (addressing/style/reply rules), profile (job/city/tools/hobbies), fact (durable specifics), or status (short-term ongoing state)",
                },
                "trigger": {
                    "type": "string",
                    "enum": [SOURCE_EXPLICIT, SOURCE_INFERRED],
                    "description": "'explicit' if the current speaker directly asked to remember it; 'inferred' if opportunistically captured from conversation",
                },
                "user_id": {
                    "type": "integer",
                    "description": "Required when trigger='inferred': immutable user_id of the message author",
                },
                "source_message_id": {
                    "type": "integer",
                    "description": "Required when trigger='inferred': message_id where the author stated this fact",
                },
                "replace_memory_id": {
                    "type": "integer",
                    "description": "Optional existing [mem:ID] to supersede when updating changed information",
                },
                "expires_in_days": {
                    "type": "integer",
                    "description": "Optional TTL in days for category='status' (1-365, default 30)",
                },
            },
            "required": ["content", "category", "trigger"],
        },
    },
}

DELETE_USER_MEMORY_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "delete_user_memory",
        "description": (
            "Delete one or more of the CURRENT speaker's own stored memories in this group when they explicitly "
            "ask to forget something. Cannot delete other members' memories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "integer",
                    "description": "Specific [mem:ID] belonging to the current speaker to delete",
                },
                "keyword": {
                    "type": "string",
                    "description": "Substring keyword matching the current speaker's memories to delete",
                },
            },
        },
    },
}


def _to_opt_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


async def exec_get_user_memory_uow(
    session_factory: SessionFactory,
    chat_id: int,
    args: dict[str, Any],
    turn_ctx: TurnMemoryContext | None = None,
    service: UserMemoryService = default_user_memory_service,
) -> dict[str, Any]:
    """短只读事务查询指定群友的活跃记忆（群未开启记忆模式时短路拒绝）。"""
    if turn_ctx is None or not mode_is_enabled(turn_ctx.chat_memory_mode):
        return {"users": [], "note": "User memory is disabled for this group."}
    async with session_factory() as session:
        return await service.get_user_memories_for_read(
            session,
            chat_id=chat_id,
            user_id=_to_opt_int(args.get("user_id")),
            speaker_name=str(args.get("speaker_name") or "").strip() or None,
        )


async def exec_save_user_memory_uow(
    session_factory: SessionFactory,
    turn_ctx: TurnMemoryContext | None,
    args: dict[str, Any],
    service: UserMemoryService = default_user_memory_service,
) -> dict[str, Any]:
    """短写事务保存或更新用户记忆。"""
    if turn_ctx is None:
        return {"saved": False, "reason": "User memory saving is unavailable in this session."}
    async with session_factory.begin() as session:
        return await service.save_memory_in_turn(
            session,
            turn_ctx,
            content=str(args.get("content") or ""),
            category=str(args.get("category") or ""),
            trigger=str(args.get("trigger") or SOURCE_EXPLICIT),
            user_id=_to_opt_int(args.get("user_id")),
            source_message_id=_to_opt_int(args.get("source_message_id")),
            replace_memory_id=_to_opt_int(args.get("replace_memory_id")),
            expires_in_days=_to_opt_int(args.get("expires_in_days")),
        )


async def exec_delete_user_memory_uow(
    session_factory: SessionFactory,
    turn_ctx: TurnMemoryContext | None,
    args: dict[str, Any],
    service: UserMemoryService = default_user_memory_service,
) -> dict[str, Any]:
    """短写事务删除当前发言人本人的记忆。"""
    if turn_ctx is None:
        return {"deleted_count": 0, "reason": "User memory deletion is unavailable in this session."}
    async with session_factory.begin() as session:
        return await service.delete_memory_in_turn(
            session,
            turn_ctx,
            memory_id=_to_opt_int(args.get("memory_id")),
            keyword=str(args.get("keyword") or "").strip() or None,
        )
