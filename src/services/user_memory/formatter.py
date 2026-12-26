"""热用户记忆与群公共常识的动态区块格式化与安全标签转义。"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from src.db.user_memory_models import GroupMemory, UserMemory, UserMemorySetting
from src.services.user_memory.constants import (
    HOT_GROUP_MEMORY_MAX_CHARS,
    HOT_GROUP_MEMORY_MAX_ITEMS,
    HOT_MEMORY_PROACTIVE_LIMIT,
    HOT_MEMORY_QUOTED_LIMIT,
    HOT_MEMORY_RECENT_OTHER_LIMIT,
    HOT_MEMORY_RECENT_OTHER_USERS,
    HOT_MEMORY_SENDER_LIMIT,
    HOT_USER_MEMORY_MAX_CHARS,
    SOURCE_EXPLICIT,
    mode_is_enabled,
    normalize_user_memory_mode,
)
from src.services.user_memory.guard import escape_prompt_delimiters, sanitize_single_line
from src.utils.timezone import get_safe_zone_info

logger = logging.getLogger("chimey.user_memory.formatter")


def _escape_memory_text(text: str) -> str:
    return escape_prompt_delimiters(text)


def _format_expiry_suffix(expires_at: datetime | None, timezone_str: str) -> str:
    if not isinstance(expires_at, datetime):
        return ""
    tz = get_safe_zone_info(timezone_str)
    local_dt = expires_at.astimezone(tz) if expires_at.tzinfo else expires_at.replace(tzinfo=tz)
    return f"[until {local_dt.strftime('%Y-%m-%d')}]"


def _format_single_memory_line(item: UserMemory, timezone_str: str) -> str:
    src_tag = "[explicit]" if item.source_type == SOURCE_EXPLICIT else ""
    exp_tag = _format_expiry_suffix(item.expires_at, timezone_str)
    safe_content = _escape_memory_text(str(item.content or ""))
    return f"- [mem:{item.id}][{item.category}]{src_tag}{exp_tag} {safe_content}"


def select_recent_active_speakers(
    items_by_id: Mapping[int, Mapping[str, Any]],
    *,
    exclude_user_ids: Iterable[int] = (),
    max_users: int = HOT_MEMORY_RECENT_OTHER_USERS,
) -> list[tuple[int, str]]:
    """从工作记忆索引中按最近发言顺序提取其他非 Bot 活跃群友 (user_id, speaker)。"""
    excluded = {int(uid) for uid in exclude_user_ids if isinstance(uid, int)}
    ordered_items = sorted(items_by_id.values(), key=lambda x: int(x.get("message_id", 0)), reverse=True)
    picked: list[tuple[int, str]] = []
    seen: set[int] = set(excluded)
    for item in ordered_items:
        if item.get("is_bot") or item.get("is_self"):
            continue
        uid = item.get("user_id")
        if not isinstance(uid, int) or isinstance(uid, bool) or uid in seen:
            continue
        seen.add(uid)
        picked.append((uid, str(item.get("speaker") or f"User {uid}")))
        if len(picked) >= max_users:
            break
    return picked


def _build_section_for_user(
    role_label: str,
    user_id: int,
    display_name: str,
    memories: list[UserMemory],
    setting: UserMemorySetting | None,
    limit: int,
    timezone_str: str,
) -> list[str]:
    if setting is not None and not setting.memory_enabled:
        return []
    auto_off = setting is not None and not setting.auto_extract_enabled
    top_items = memories[:limit]
    if not top_items and not auto_off:
        return []
    safe_name = sanitize_single_line(display_name) or f"User {user_id}"
    auto_note = " [auto_capture: OFF]" if auto_off else ""
    lines = [f"{role_label}: {safe_name} (user_id:{user_id}){auto_note}"]
    for item in top_items:
        lines.append(_format_single_memory_line(item, timezone_str))
    return lines


def format_hot_user_memory_block(
    *,
    sender: tuple[int, str] | None,
    quoted: tuple[int, str] | None,
    recent_others: list[tuple[int, str]],
    memories_by_user: Mapping[int, list[UserMemory]],
    settings_by_user: Mapping[int, UserMemorySetting],
    timezone_str: str = "Asia/Shanghai",
    sender_limit: int = HOT_MEMORY_SENDER_LIMIT,
    quoted_limit: int = HOT_MEMORY_QUOTED_LIMIT,
    other_limit: int = HOT_MEMORY_RECENT_OTHER_LIMIT,
    max_chars: int = HOT_USER_MEMORY_MAX_CHARS,
) -> str | None:
    """装配动态区 `<untrusted_user_memory>` 文本块（严格预算截断，零系统提示词缓存污染）。"""
    sections: list[list[str]] = []
    if sender is not None:
        uid, name = sender
        sec = _build_section_for_user(
            "Current Speaker",
            uid,
            name,
            list(memories_by_user.get(uid, ())),
            settings_by_user.get(uid),
            sender_limit,
            timezone_str,
        )
        if sec:
            sections.append(sec)
    if quoted is not None and (sender is None or quoted[0] != sender[0]):
        uid, name = quoted
        sec = _build_section_for_user(
            "Quoted Speaker",
            uid,
            name,
            list(memories_by_user.get(uid, ())),
            settings_by_user.get(uid),
            quoted_limit,
            timezone_str,
        )
        if sec:
            sections.append(sec)
    for uid, name in recent_others:
        sec = _build_section_for_user(
            "Recent Participant",
            uid,
            name,
            list(memories_by_user.get(uid, ())),
            settings_by_user.get(uid),
            other_limit,
            timezone_str,
        )
        if sec:
            sections.append(sec)

    if not sections:
        return None

    body_lines: list[str] = []
    used_chars = 0
    for sec in sections:
        for line in sec:
            projected = used_chars + len(line) + 1
            if projected > max_chars:
                break
            body_lines.append(line)
            used_chars = projected
        if used_chars >= max_chars:
            break

    if not body_lines:
        return None
    body = "\n".join(body_lines)
    return f"<untrusted_user_memory>\n{body}\n</untrusted_user_memory>"


def format_hot_group_memory_block(
    items: list[GroupMemory],
    *,
    max_items: int = HOT_GROUP_MEMORY_MAX_ITEMS,
    max_chars: int = HOT_GROUP_MEMORY_MAX_CHARS,
) -> str | None:
    """装配动态区 `<untrusted_group_memory>` 群级公共常识块。"""
    if not items:
        return None
    lines: list[str] = []
    used_chars = 0
    for item in items[:max_items]:
        safe = _escape_memory_text(str(item.content or ""))
        line = f"- [gmem:{item.id}][{item.category}] {safe}"
        if used_chars + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used_chars += len(line) + 1
    if not lines:
        return None
    return "<untrusted_group_memory>\n" + "\n".join(lines) + "\n</untrusted_group_memory>"


async def load_hot_memory_blocks(
    session: Any,
    *,
    um_repo: Any,
    gm_repo: Any,
    chat_id: int,
    chat_memory_mode: str,
    timezone_str: str,
    sender: tuple[int, str] | None = None,
    quoted: tuple[int, str] | None = None,
    recent_context: Any = None,
    proactive_mode: bool = False,
) -> tuple[str | None, str | None]:
    """一次短只读会话内拉取并装配 (user_memory_block, group_memory_block)。"""
    group_items = await gm_repo.list_active(session, chat_id)
    group_block = format_hot_group_memory_block(group_items)
    if not mode_is_enabled(chat_memory_mode):
        return None, group_block

    exclude: list[int] = []
    if sender is not None:
        exclude.append(sender[0])
    if quoted is not None:
        exclude.append(quoted[0])
    items_by_id = getattr(recent_context, "items_by_id", None)
    recent_others = (
        []
        if proactive_mode or not isinstance(items_by_id, dict)
        else select_recent_active_speakers(items_by_id, exclude_user_ids=exclude)
    )
    all_uids = [
        *([sender[0]] if sender is not None else []),
        *([quoted[0]] if quoted is not None else []),
        *[uid for uid, _ in recent_others],
    ]
    if not all_uids:
        return None, group_block

    memories_by_user = await um_repo.list_active_for_users(session, chat_id, all_uids)
    settings_by_user = await um_repo.get_settings_for_users(session, chat_id, all_uids)
    user_block = format_hot_user_memory_block(
        sender=sender,
        quoted=quoted,
        recent_others=recent_others,
        memories_by_user=memories_by_user,
        settings_by_user=settings_by_user,
        timezone_str=timezone_str,
        sender_limit=HOT_MEMORY_PROACTIVE_LIMIT if proactive_mode else HOT_MEMORY_SENDER_LIMIT,
    )
    return user_block, group_block


async def load_proactive_memory_blocks(
    session: Any,
    *,
    um_repo: Any,
    gm_repo: Any,
    chat_record: Any,
    chat_id: int,
    target_user_id: int | None,
    target_speaker: str | None,
    timezone_str: str,
) -> tuple[str | None, str | None]:
    """在主动搭话已有短只读事务内加载目标用户 Top 5 记忆与群公共常识。"""
    try:
        raw_mode = getattr(chat_record, "user_memory_mode", None) if chat_record else None
        mem_mode = normalize_user_memory_mode(raw_mode if isinstance(raw_mode, str) else None)
        sender = (
            (int(target_user_id), str(target_speaker or f"User {target_user_id}"))
            if isinstance(target_user_id, int) and not isinstance(target_user_id, bool)
            else None
        )
        return await load_hot_memory_blocks(
            session,
            um_repo=um_repo,
            gm_repo=gm_repo,
            chat_id=chat_id,
            chat_memory_mode=mem_mode,
            timezone_str=timezone_str,
            sender=sender,
            proactive_mode=True,
        )
    except Exception as exc:
        logger.debug("加载主动搭话热记忆降级跳过 (chat=%s): %s", chat_id, exc)
        return None, None
