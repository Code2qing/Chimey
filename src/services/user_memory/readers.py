"""用户记忆只读查询与群公共常识写入辅助（供 UserMemoryService 委托调用，保持模块轻量）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.user_memory_models import GroupMemory
from src.services.user_memory.constants import DEFAULT_GROUP_MEMORY_MAX_ITEMS
from src.services.user_memory.guard import normalize_for_dedup, validate_group_memory_payload


async def read_user_memories_in_chat(
    session: AsyncSession,
    *,
    um_repo: Any,
    u_repo: Any,
    chat_id: int,
    user_id: int | None = None,
    speaker_name: str | None = None,
) -> dict[str, Any]:
    """只读查询本群某位成员的活跃记忆（校验本群归属防跨群信息泄露，遵守隐私开关）。"""
    resolved_users: list[tuple[int, str]] = []
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        has_presence = True
        if hasattr(um_repo, "user_has_group_presence"):
            has_presence = await um_repo.user_has_group_presence(session, chat_id, user_id)
        if not has_presence:
            return {"users": []}
        user_obj = await u_repo.get_user(session, user_id)
        display = user_obj.current_full_name if user_obj else f"User {user_id}"
        resolved_users.append((user_id, display))
    elif speaker_name and speaker_name.strip():
        matched = await u_repo.resolve_user_by_name(session, speaker_name.strip(), chat_id=chat_id)
        for u in matched[:5]:
            resolved_users.append((int(u.user_id), str(u.current_full_name)))
    else:
        return {"users": [], "note": "Provide user_id or speaker_name."}

    if not resolved_users:
        return {"users": []}

    uids = [uid for uid, _ in resolved_users]
    memories_map = await um_repo.list_active_for_users(session, chat_id, uids)
    settings_map = await um_repo.get_settings_for_users(session, chat_id, uids)

    output_users: list[dict[str, Any]] = []
    for uid, name in resolved_users:
        setting = settings_map.get(uid)
        if setting is not None and not setting.memory_enabled:
            continue
        items = [
            {
                "memory_id": int(m.id),
                "category": m.category,
                "content": m.content,
                "source_type": m.source_type,
                "expires_at": m.expires_at.isoformat() if isinstance(m.expires_at, datetime) else None,
            }
            for m in memories_map.get(uid, ())
        ]
        output_users.append({"user_id": uid, "speaker": name, "memories": items})
    return {"users": output_users}


async def add_group_memory_checked(
    session: AsyncSession,
    *,
    gm_repo: Any,
    chat_id: int,
    content: str,
    category: str = "context",
    created_by_user_id: int | None = None,
) -> tuple[GroupMemory | None, str | None]:
    """带群行锁、安全校验、归一化去重与 5 条硬上限校验的群公共常识写入。"""
    cleaned, cat, err = validate_group_memory_payload(content, category)
    if err or cleaned is None or cat is None:
        return None, err or "Invalid group memory."
    if hasattr(gm_repo, "lock_chat_for_write"):
        await gm_repo.lock_chat_for_write(session, chat_id)
    existing_items = await gm_repo.list_active(
        session, chat_id, limit=DEFAULT_GROUP_MEMORY_MAX_ITEMS + 1
    )
    norm_new = normalize_for_dedup(cleaned)
    if any(normalize_for_dedup(item.content) == norm_new for item in existing_items):
        return None, "Duplicate group memory already exists."
    if len(existing_items) >= DEFAULT_GROUP_MEMORY_MAX_ITEMS:
        return None, f"Group memory limit ({DEFAULT_GROUP_MEMORY_MAX_ITEMS}) reached."
    created = await gm_repo.create_memory(
        session,
        chat_id=chat_id,
        content=cleaned,
        category=cat,
        created_by_user_id=created_by_user_id,
    )
    return created, None
