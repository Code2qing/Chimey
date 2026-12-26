from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    UserRepository,
)
from src.db.repositories import (
    user_repo as default_user_repo,
)
from src.db.repositories.chunk_hydration import fetch_messages_for_chunks, hydrate_chunks_content
from src.db.session import SessionFactory
from src.services.global_config import get_global_config
from src.services.search import HybridSearchService
from src.services.search import hybrid_search_service as default_search_service
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone


def _format_episodic_chunks(
    chunks: list[dict[str, Any]], timezone_str: str
) -> list[dict[str, Any]]:
    """统一格式化分块检索输出载荷"""
    return [
        {
            "chunk_id": c["id"],
            "content": c.get("content", c.get("raw_content", "")),
            "start_time": format_datetime_for_chat(c["start_time"], timezone_str),
            "end_time": format_datetime_for_chat(c["end_time"], timezone_str),
        }
        for c in chunks
    ]


async def _resolve_episodic_user_ids(
    session: AsyncSession,
    chat_id: int,
    speaker_name: str | None,
    user_repo: UserRepository,
) -> tuple[list[int] | None, bool]:
    """解析目标群组长期记忆检索中的发言人不可变 user_id 列表。

    返回 ``(user_ids, short_circuit_empty)``：
    - 未指定发言人：返回 ``(None, False)``；
    - 指定了发言人但在 users 表中无该群匹配：返回 ``([], True)`` 触发短路返回空结果；
    - 命中 1 个或多个同名用户：返回全部不可变 user_id 列表。
    """
    clean_speaker = speaker_name.strip() if speaker_name else ""
    if not clean_speaker:
        return None, False
    resolved_users = await user_repo.resolve_user_by_name(session, clean_speaker, chat_id=chat_id)
    if not resolved_users:
        return [], True
    return [u.user_id for u in resolved_users], False


async def exec_search_episodic_memory(
    session: AsyncSession,
    chat_id: int,
    query: str,
    speaker_name: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    limit: int = 5,
    timezone_str: str = "Asia/Shanghai",
    search_service: HybridSearchService = default_search_service,
    user_repo: UserRepository = default_user_repo,
) -> list[dict[str, Any]]:
    """在长期会话分块中执行向量 + 关键词混合检索并精排

    .. deprecated::
        本函数持同一 DB 会话横跨 embed 与 rerank 两段外部 HTTP 调用（旧的长会话
        模式），新代码请改用 :func:`exec_search_episodic_memory_uow`（三段式：
        Embedding HTTP -> 短只读 DB 会话 -> Rerank HTTP）。本函数仅因
        ``tests/test_search.py`` 仍在使用而保留，行为不变，未来删除前需先迁移该测试。
    """
    user_ids, short_circuit = await _resolve_episodic_user_ids(
        session, chat_id, speaker_name, user_repo
    )
    if short_circuit:
        return []

    st_dt = parse_iso_with_chat_timezone(start_time, timezone_str) if start_time else None
    et_dt = parse_iso_with_chat_timezone(end_time, timezone_str) if end_time else None

    actual_limit = min(max(1, limit), 10)
    first_stage_limit = max(25, actual_limit * 3)

    search_kwargs: dict[str, Any] = {
        "session": session,
        "chat_id": chat_id,
        "query": query,
        "participant_user_id": user_ids[0] if user_ids and len(user_ids) == 1 else None,
        "first_stage_limit": first_stage_limit,
        "final_limit": actual_limit,
        "start_time": st_dt,
        "end_time": et_dt,
        "timezone_str": timezone_str,
    }
    if user_ids and len(user_ids) > 1:
        search_kwargs["participant_user_ids"] = user_ids

    chunks = await search_service.search(**search_kwargs)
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
    search_service: HybridSearchService = default_search_service,
    user_repo: UserRepository = default_user_repo,
    *,
    include_user_id: bool = False,
    observed_ids_sink: set[int] | None = None,
) -> list[dict[str, Any]]:
    """三段式长期记忆检索：Embedding HTTP -> 短只读 DB 会话 -> Rerank HTTP（按需补齐 user_id 与真实消息 ID）"""
    if not query.strip():
        return []
    st_dt = parse_iso_with_chat_timezone(start_time, timezone_str) if start_time else None
    et_dt = parse_iso_with_chat_timezone(end_time, timezone_str) if end_time else None
    actual_limit = min(max(1, limit), 10)
    first_stage_limit = max(25, actual_limit * 3)

    query_vector, embed_elapsed = await search_service.compute_query_embedding(query)
    async with session_factory() as session:
        user_ids, short_circuit = await _resolve_episodic_user_ids(
            session, chat_id, speaker_name, user_repo
        )
        if short_circuit:
            return []

        stage1_kwargs: dict[str, Any] = {
            "session": session,
            "chat_id": chat_id,
            "query": query,
            "query_vector": query_vector,
            "embed_elapsed": embed_elapsed,
            "participant_user_id": user_ids[0] if user_ids and len(user_ids) == 1 else None,
            "candidate_limit": first_stage_limit,
            "final_limit": actual_limit,
            "start_time": st_dt,
            "end_time": et_dt,
            "timezone_str": timezone_str,
        }
        if user_ids and len(user_ids) > 1:
            stage1_kwargs["participant_user_ids"] = user_ids
        candidates = await search_service.retrieve_stage1(**stage1_kwargs)

    chunks = await search_service.finalize_rerank(
        chat_id=chat_id,
        query=query,
        candidates=candidates,
        final_limit=actual_limit,
    )
    if (include_user_id or observed_ids_sink is not None) and chunks:
        chunks_with_ranges = [
            c
            for c in chunks
            if c.get("start_message_id") is not None and c.get("end_message_id") is not None
        ]
        if chunks_with_ranges:
            async with session_factory() as session:
                if observed_ids_sink is not None:
                    msgs_by_chunk = await fetch_messages_for_chunks(
                        session, chunks_with_ranges, include_users=False
                    )
                    for msg_list in msgs_by_chunk.values():
                        for m in msg_list:
                            mid = m.get("message_id")
                            if isinstance(mid, int):
                                observed_ids_sink.add(mid)
                if include_user_id:
                    uid_content = await hydrate_chunks_content(
                        session,
                        chunks_with_ranges,
                        timezone_str=timezone_str,
                        max_single_message_length=get_global_config().chunker_single_message_max_length,
                        include_user_id=True,
                    )
                    chunks = [
                        {**c, "content": uid_content[c["id"]]} if c.get("id") in uid_content else c
                        for c in chunks
                    ]
    return _format_episodic_chunks(chunks, timezone_str)
