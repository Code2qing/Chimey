from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    MessageRepository,
    UserRepository,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.db.repositories import (
    user_repo as default_user_repo,
)


async def _resolve_speaker_metadata(
    session: AsyncSession,
    speaker_name: str | None,
    user_repo: UserRepository,
) -> tuple[list[int], dict[str, Any] | None]:
    """解析发言人不可变 user_id 与历史更名信息"""
    if not speaker_name:
        return [], None
    resolved_users = await user_repo.resolve_user_by_name(session, speaker_name)
    if not resolved_users:
        return [], None
    matched_ids = [u.user_id for u in resolved_users]
    primary = resolved_users[0]
    meta = {
        "user_id": primary.user_id,
        "current_name": primary.current_full_name,
        "current_username": primary.current_username,
        "historical_names": primary.historical_names,
        "historical_usernames": primary.historical_usernames,
        "notice": f"用户【{primary.current_full_name}】的历史发言可能以其曾用名记录，系统已通过不可变 user_id 完整召回。",
    }
    return matched_ids, meta


def _append_next_cursor(
    result: dict[str, Any], messages: list[Any], has_more: bool, order: str
) -> None:
    """按分页排序方向附加上下游标"""
    if not has_more or not messages:
        return
    last_msg = messages[-1]
    if isinstance(last_msg, dict) and "message_id" in last_msg:
        key = "next_before_message_id" if order == "desc" else "next_after_message_id"
        result[key] = last_msg["message_id"]


async def exec_search_chat_history(
    session: AsyncSession,
    chat_id: int,
    start_time: str,
    end_time: str,
    speaker_name: str | None = None,
    keywords: str | None = None,
    limit: int = 50,
    order: str = "asc",
    after_message_id: int | None = None,
    before_message_id: int | None = None,
    timezone_str: str = "Asia/Shanghai",
    message_repo: MessageRepository | None = None,
    user_repo: UserRepository | None = None,
) -> dict[str, Any]:
    """检索指定时间区间的原始群聊记录（支持不可变 user_id 实体消歧与时区防呆对齐）"""
    m_repo = message_repo or default_message_repo
    u_repo = user_repo or default_user_repo

    matched_user_ids, entity_metadata = await _resolve_speaker_metadata(
        session, speaker_name, u_repo
    )

    messages, has_more = await m_repo.search_chat_history(
        session=session,
        chat_id=chat_id,
        start_time=start_time,
        end_time=end_time,
        user_ids=matched_user_ids or None,
        speaker_name=speaker_name if not matched_user_ids else None,
        keywords=keywords,
        limit=limit,
        order=order,
        after_message_id=after_message_id,
        before_message_id=before_message_id,
        timezone_str=timezone_str,
    )

    result: dict[str, Any] = {
        "entity_resolution": entity_metadata,
        "messages": messages,
        "has_more": has_more,
    }
    _append_next_cursor(result, messages, has_more, order)
    return result


async def exec_count_messages_or_events(
    session: AsyncSession,
    chat_id: int,
    start_time: str,
    end_time: str,
    keywords: list[str],
    speaker_name: str | None = None,
    timezone_str: str = "Asia/Shanghai",
    message_repo: MessageRepository | None = None,
    user_repo: UserRepository | None = None,
) -> dict[str, Any]:
    """统计时间段内的关键词匹配频次与样本提取（支持不可变 user_id 穿透改名与时区防呆对齐）"""
    m_repo = message_repo or default_message_repo
    u_repo = user_repo or default_user_repo

    matched_user_ids, entity_metadata = await _resolve_speaker_metadata(
        session, speaker_name, u_repo
    )

    stats = await m_repo.count_messages_or_events(
        session=session,
        chat_id=chat_id,
        start_time=start_time,
        end_time=end_time,
        keywords=keywords,
        user_ids=matched_user_ids or None,
        speaker_name=speaker_name if not matched_user_ids else None,
        timezone_str=timezone_str,
    )
    if entity_metadata:
        stats["entity_resolution"] = {
            "user_id": entity_metadata["user_id"],
            "current_name": entity_metadata["current_name"],
            "historical_names": entity_metadata["historical_names"],
        }
    return stats


async def exec_get_message_context(
    session: AsyncSession,
    chat_id: int,
    message_id: int,
    before_limit: int = 5,
    after_limit: int = 5,
    timezone_str: str = "Asia/Shanghai",
    message_repo: MessageRepository | None = None,
) -> dict[str, Any]:
    """以指定的 message_id 为中心锚点，获取其前后指定条数的原始群聊上下文"""
    m_repo = message_repo or default_message_repo
    actual_before = max(0, min(before_limit, 50))
    actual_after = max(0, min(after_limit, 50))
    return await m_repo.get_message_context(
        session=session,
        chat_id=chat_id,
        message_id=message_id,
        before_limit=actual_before,
        after_limit=actual_after,
        timezone_str=timezone_str,
    )
