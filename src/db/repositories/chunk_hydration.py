"""会话分块按消息区间批量回查 messages (+ users) 并拼装正文的仓储辅助模块。"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import BigInteger, Integer, bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import Chat
from src.utils.formatting import DEFAULT_SINGLE_MESSAGE_MAX_LENGTH, format_chunk_messages

# 单分块回查消息硬上限，防止历史异常大跨度区间引发慢查询或 OOM
MAX_MESSAGES_PER_CHUNK = 200

_ARRAY_BIND_PARAMS = (
    bindparam("chunk_ids", type_=ARRAY(BigInteger)),
    bindparam("chat_ids", type_=ARRAY(BigInteger)),
    bindparam("start_msg_ids", type_=ARRAY(BigInteger)),
    bindparam("end_msg_ids", type_=ARRAY(BigInteger)),
    bindparam("max_msgs_per_chunk", type_=Integer),
)

_HYDRATE_WITH_USERS_SQL = text(
    """
    SELECT
        r.chunk_id,
        m.message_id,
        m.reply_to_message_id,
        m.user_id,
        m.is_bot,
        m.is_self,
        m.full_name,
        m.username,
        u.current_full_name,
        u.current_username,
        m.text,
        m.created_at
    FROM unnest(
        :chunk_ids,
        :chat_ids,
        :start_msg_ids,
        :end_msg_ids
    ) AS r(chunk_id, chat_id, start_msg_id, end_msg_id)
    JOIN LATERAL (
        SELECT
            msg.message_id,
            msg.reply_to_message_id,
            msg.user_id,
            msg.is_bot,
            msg.is_self,
            msg.full_name,
            msg.username,
            msg.text,
            msg.created_at
        FROM messages msg
        WHERE msg.chat_id = r.chat_id
          AND msg.message_id >= r.start_msg_id
          AND msg.message_id <= r.end_msg_id
        ORDER BY msg.created_at ASC, msg.message_id ASC
        LIMIT :max_msgs_per_chunk
    ) m ON TRUE
    LEFT JOIN users u
      ON u.user_id = m.user_id
    ORDER BY r.chunk_id ASC, m.created_at ASC, m.message_id ASC;
    """
).bindparams(*_ARRAY_BIND_PARAMS)

_HYDRATE_WITHOUT_USERS_SQL = text(
    """
    SELECT
        r.chunk_id,
        m.message_id,
        m.reply_to_message_id,
        m.user_id,
        m.full_name,
        m.username,
        m.text,
        m.created_at
    FROM unnest(
        :chunk_ids,
        :chat_ids,
        :start_msg_ids,
        :end_msg_ids
    ) AS r(chunk_id, chat_id, start_msg_id, end_msg_id)
    JOIN LATERAL (
        SELECT
            msg.message_id,
            msg.reply_to_message_id,
            msg.user_id,
            msg.full_name,
            msg.username,
            msg.text,
            msg.created_at
        FROM messages msg
        WHERE msg.chat_id = r.chat_id
          AND msg.message_id >= r.start_msg_id
          AND msg.message_id <= r.end_msg_id
        ORDER BY msg.created_at ASC, msg.message_id ASC
        LIMIT :max_msgs_per_chunk
    ) m ON TRUE
    ORDER BY r.chunk_id ASC, m.created_at ASC, m.message_id ASC;
    """
).bindparams(*_ARRAY_BIND_PARAMS)


def extract_chunk_range(chunk: Any) -> tuple[int, int, int, int] | None:
    """从分块字典或 ORM 对象提取 (chunk_id, chat_id, start_message_id, end_message_id)。"""
    if isinstance(chunk, Mapping):
        cid = chunk.get("id")
        chat_id = chunk.get("chat_id")
        start_mid = chunk.get("start_message_id")
        end_mid = chunk.get("end_message_id")
    else:
        cid = getattr(chunk, "id", None)
        chat_id = getattr(chunk, "chat_id", None)
        start_mid = getattr(chunk, "start_message_id", None)
        end_mid = getattr(chunk, "end_message_id", None)
    if cid is None or chat_id is None or start_mid is None or end_mid is None:
        return None
    return int(cid), int(chat_id), int(start_mid), int(end_mid)


def _dedup_chunk_ranges(chunks: Sequence[Any]) -> list[tuple[int, int, int, int]]:
    """提取合法分块区间并按 chunk_id 去重，避免重复拼接。"""
    seen: set[int] = set()
    ranges: list[tuple[int, int, int, int]] = []
    for chunk in chunks:
        extracted = extract_chunk_range(chunk)
        if extracted is None or extracted[0] in seen:
            continue
        seen.add(extracted[0])
        ranges.append(extracted)
    return ranges


async def _fetch_messages_by_ranges(
    session: AsyncSession,
    ranges: list[tuple[int, int, int, int]],
    *,
    include_users: bool = True,
    max_messages_per_chunk: int = MAX_MESSAGES_PER_CHUNK,
) -> dict[int, list[dict[str, Any]]]:
    if not ranges:
        return {}
    params = {
        "chunk_ids": [r[0] for r in ranges],
        "chat_ids": [r[1] for r in ranges],
        "start_msg_ids": [r[2] for r in ranges],
        "end_msg_ids": [r[3] for r in ranges],
        "max_msgs_per_chunk": max(1, int(max_messages_per_chunk)),
    }
    sql = _HYDRATE_WITH_USERS_SQL if include_users else _HYDRATE_WITHOUT_USERS_SQL
    res = await session.execute(sql, params)

    grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in res.fetchall():
        grouped[int(row.chunk_id)].append(
            {
                "message_id": row.message_id,
                "reply_to_message_id": row.reply_to_message_id,
                "user_id": row.user_id,
                "is_bot": bool(getattr(row, "is_bot", False)),
                "is_self": bool(getattr(row, "is_self", False)),
                "full_name": row.full_name,
                "username": row.username,
                "current_full_name": getattr(row, "current_full_name", None)
                if include_users
                else None,
                "current_username": getattr(row, "current_username", None)
                if include_users
                else None,
                "text": row.text,
                "created_at": row.created_at,
            }
        )
    return dict(grouped)


async def fetch_messages_for_chunks(
    session: AsyncSession,
    chunks: Sequence[Any],
    *,
    include_users: bool = True,
    max_messages_per_chunk: int = MAX_MESSAGES_PER_CHUNK,
) -> dict[int, list[dict[str, Any]]]:
    """一次 SQL 批量按 (chat_id, start_message_id..end_message_id) 回查各分块对应的原始消息。"""
    ranges = _dedup_chunk_ranges(chunks)
    return await _fetch_messages_by_ranges(
        session,
        ranges,
        include_users=include_users,
        max_messages_per_chunk=max_messages_per_chunk,
    )


async def fetch_chat_timezones(
    session: AsyncSession,
    chat_ids: Sequence[int],
) -> dict[int, str]:
    """批量查询涉及群组的时区配置，缺省时回退 Asia/Shanghai。"""
    unique_ids = sorted({int(cid) for cid in chat_ids})
    if not unique_ids:
        return {}
    stmt = select(Chat.chat_id, Chat.timezone).where(Chat.chat_id.in_(unique_ids))
    res = await session.execute(stmt)
    return {int(row.chat_id): (row.timezone or "Asia/Shanghai") for row in res.fetchall()}


async def hydrate_chunks_content(
    session: AsyncSession,
    chunks: Sequence[Any],
    *,
    timezone_str: str | None = None,
    max_single_message_length: int = DEFAULT_SINGLE_MESSAGE_MAX_LENGTH,
    max_messages_per_chunk: int = MAX_MESSAGES_PER_CHUNK,
    include_user_id: bool = False,
) -> dict[int, str]:
    """批量回查 messages + users 并按统一规范拼装各分块的可读对话文本。"""
    ranges = _dedup_chunk_ranges(chunks)
    if not ranges:
        return {}

    messages_by_chunk = await _fetch_messages_by_ranges(
        session,
        ranges,
        include_users=True,
        max_messages_per_chunk=max_messages_per_chunk,
    )
    if not messages_by_chunk:
        return {}

    tz_map = (
        {}
        if timezone_str is not None
        else await fetch_chat_timezones(session, [r[1] for r in ranges])
    )
    chunk_to_chat = {r[0]: r[1] for r in ranges}

    hydrated: dict[int, str] = {}
    for cid, msgs in messages_by_chunk.items():
        if not msgs:
            continue
        resolved_tz = (
            timezone_str
            if timezone_str is not None
            else tz_map.get(chunk_to_chat[cid], "Asia/Shanghai")
        )
        content = format_chunk_messages(
            msgs,
            timezone_str=resolved_tz,
            max_single_message_length=max_single_message_length,
            include_user_id=include_user_id,
        )
        if content:
            hydrated[cid] = content
    return hydrated
