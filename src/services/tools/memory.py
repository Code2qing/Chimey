from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    UserRepository,
)
from src.db.repositories import (
    user_repo as default_user_repo,
)
from src.services.search import HybridSearchService
from src.services.tools.web_search import WebSearchService
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone


async def _resolve_episodic_user(
    session: AsyncSession,
    speaker_name: str | None,
    user_repo: UserRepository,
) -> tuple[int | None, list[str] | None]:
    """解析长期记忆检索中的发言人 user_id 与历史别名"""
    if not speaker_name:
        return None, None
    resolved_users = await user_repo.resolve_user_by_name(session, speaker_name)
    if not resolved_users:
        return None, None
    target_user = resolved_users[0]
    aliases = [target_user.current_full_name, *(target_user.historical_names or [])]
    return target_user.user_id, aliases


async def exec_search_episodic_memory(
    session: AsyncSession,
    chat_id: int,
    query: str,
    speaker_name: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    limit: int = 5,
    timezone_str: str = "Asia/Shanghai",
    search_service: HybridSearchService | None = None,
    user_repo: UserRepository | None = None,
) -> list[dict[str, Any]]:
    """在长期会话分块中执行向量 + 关键词混合检索并精排"""
    service = search_service or HybridSearchService()
    u_repo = user_repo or default_user_repo

    user_id, alias_names = await _resolve_episodic_user(session, speaker_name, u_repo)
    st_dt = parse_iso_with_chat_timezone(start_time, timezone_str) if start_time else None
    et_dt = parse_iso_with_chat_timezone(end_time, timezone_str) if end_time else None

    actual_limit = min(limit, 10)
    first_stage_limit = max(25, actual_limit * 3)

    chunks = await service.search(
        session=session,
        chat_id=chat_id,
        query=query,
        participant_user_id=user_id,
        alias_names=alias_names,
        first_stage_limit=first_stage_limit,
        final_limit=actual_limit,
        start_time=st_dt,
        end_time=et_dt,
    )
    return [
        {
            "chunk_id": c["id"],
            "raw_content": c["raw_content"],
            "start_time": format_datetime_for_chat(c["start_time"], timezone_str),
            "end_time": format_datetime_for_chat(c["end_time"], timezone_str),
        }
        for c in chunks
    ]


async def exec_web_search(
    query: str,
    max_results: int = 5,
    web_search_service: WebSearchService | None = None,
) -> dict[str, Any]:
    """执行网络搜索引擎检索"""
    service = web_search_service or WebSearchService()
    return await service.search(query=query, max_results=max_results)
