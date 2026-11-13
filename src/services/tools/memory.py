from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    UserRepository,
)
from src.db.repositories import (
    user_repo as default_user_repo,
)
from src.db.session import SessionFactory
from src.services.search import HybridSearchService
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone


def _format_episodic_chunks(
    chunks: list[dict[str, Any]], timezone_str: str
) -> list[dict[str, Any]]:
    """统一格式化分块检索输出载荷"""
    return [
        {
            "chunk_id": c["id"],
            "raw_content": c["raw_content"],
            "start_time": format_datetime_for_chat(c["start_time"], timezone_str),
            "end_time": format_datetime_for_chat(c["end_time"], timezone_str),
        }
        for c in chunks
    ]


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
    """在长期会话分块中执行向量 + 关键词混合检索并精排

    .. deprecated::
        本函数持同一 DB 会话横跨 embed 与 rerank 两段外部 HTTP 调用（旧的长会话
        模式），新代码请改用 :func:`exec_search_episodic_memory_uow`（三段式：
        Embedding HTTP -> 短只读 DB 会话 -> Rerank HTTP）。本函数仅因
        ``tests/test_search.py:226`` 仍在使用而保留，行为不变，未来删除前需先
        迁移该测试。
    """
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
    return _format_episodic_chunks(chunks, timezone_str)


async def exec_search_episodic_memory_uow(
    session_factory: SessionFactory,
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
    """三段式长期记忆检索：Embedding HTTP -> 短只读 DB 会话 -> Rerank HTTP"""
    if not query.strip():
        return []
    service = search_service or HybridSearchService()
    u_repo = user_repo or default_user_repo
    st_dt = parse_iso_with_chat_timezone(start_time, timezone_str) if start_time else None
    et_dt = parse_iso_with_chat_timezone(end_time, timezone_str) if end_time else None
    actual_limit = min(limit, 10)
    first_stage_limit = max(25, actual_limit * 3)

    query_vector, embed_elapsed = await service.compute_query_embedding(query)
    async with session_factory() as session:
        user_id, alias_names = await _resolve_episodic_user(session, speaker_name, u_repo)
        candidates = await service.retrieve_stage1(
            session=session,
            chat_id=chat_id,
            query=query,
            query_vector=query_vector,
            embed_elapsed=embed_elapsed,
            participant_user_id=user_id,
            alias_names=alias_names,
            candidate_limit=first_stage_limit,
            start_time=st_dt,
            end_time=et_dt,
        )
    chunks = await service.finalize_rerank(
        chat_id=chat_id,
        query=query,
        candidates=candidates,
        final_limit=actual_limit,
    )
    return _format_episodic_chunks(chunks, timezone_str)
