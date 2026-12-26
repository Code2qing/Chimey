"""MCP 只读群聊检索工具注册（7 个只读工具，不包含 web_search 与任何写工具，不做跨群检索）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    ChatRepository,
    GroupMemoryRepository,
    MessageRepository,
    UserMemoryRepository,
    UserRepository,
)
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import group_memory_repo as default_group_memory_repo
from src.db.repositories import message_repo as default_message_repo
from src.db.repositories import user_memory_repo as default_user_memory_repo
from src.db.repositories import user_repo as default_user_repo
from src.db.session import SessionFactory, async_session_factory
from src.services.search import HybridSearchService
from src.services.search import hybrid_search_service as default_search_service
from src.services.tools.history import (
    exec_count_messages_or_events,
    exec_get_message_context,
    exec_search_chat_history,
)
from src.services.tools.memory import exec_search_episodic_memory_uow
from src.services.user_memory.constants import mode_is_enabled
from src.services.user_memory.service import UserMemoryService
from src.utils.timezone import (
    format_datetime_for_chat,
    get_safe_zone_info,
    parse_iso_with_chat_timezone,
)

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_MAX_COUNT_KEYWORDS = 50

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


@dataclass(frozen=True, slots=True)
class MCPToolContext:
    """MCP 工具运行依赖上下文（支持显式依赖注入与测试隔离）。"""

    session_factory: SessionFactory = async_session_factory
    allowed_chat_ids: frozenset[int] | None = None
    chat_repo: ChatRepository = default_chat_repo
    message_repo: MessageRepository = default_message_repo
    user_repo: UserRepository = default_user_repo
    search_service: HybridSearchService = default_search_service
    user_memory_repo: UserMemoryRepository = default_user_memory_repo
    group_memory_repo: GroupMemoryRepository = default_group_memory_repo


def _ensure_chat_allowed(ctx: MCPToolContext, chat_id: int) -> None:
    """统一校验目标 chat_id 是否在 MCP 白名单内。"""
    if ctx.allowed_chat_ids is not None and chat_id not in ctx.allowed_chat_ids:
        raise ToolError(
            f"Access denied for chat_id={chat_id} (not in MCP_ALLOWED_CHAT_IDS)."
        )


async def _resolve_chat_in_session(
    ctx: MCPToolContext,
    session: AsyncSession,
    chat_id: int,
) -> tuple[int, str, str]:
    """在已有短只读会话内轻量读取群组元信息（不预加载人设/TTS 关联）。"""
    meta = await ctx.chat_repo.get_chat_metadata(session, chat_id)
    if meta is None:
        raise ToolError(
            f"Group chat_id={chat_id} not found. Call list_chats first to inspect available groups."
        )
    return meta


def _raise_if_tool_error(payload: Any) -> None:
    """将底层查询工具返回的错误字典转为标准 MCP ToolError。"""
    if isinstance(payload, dict) and payload.get("error"):
        raise ToolError(str(payload["error"]))
    if isinstance(payload, list) and len(payload) == 1:
        first = payload[0]
        if isinstance(first, dict) and first.get("error"):
            raise ToolError(str(first["error"]))


def _validate_optional_iso_range(
    start_time: str | None,
    end_time: str | None,
    timezone_str: str,
) -> None:
    """在调用外部 Embedding HTTP 前先单独校验可选时间参数，避免误报非时间 ValueError。"""
    try:
        if start_time:
            parse_iso_with_chat_timezone(start_time, timezone_str)
        if end_time:
            parse_iso_with_chat_timezone(end_time, timezone_str)
    except ValueError as exc:
        raise ToolError(f"Invalid timestamp format: {exc}") from exc


def _format_chat_summary(entry: dict[str, Any]) -> dict[str, Any]:
    """格式化单个群组摘要，附带该群时区下的当前 ISO-8601 时间与最新消息时间。"""
    chat = entry["chat"]
    tz_str = str(chat.timezone or "Asia/Shanghai")
    tz = get_safe_zone_info(tz_str)
    latest_at = entry["latest_message_at"]
    return {
        "chat_id": int(chat.chat_id),
        "title": str(chat.title or ""),
        "timezone": tz_str,
        "current_time": datetime.now(tz).isoformat(timespec="seconds"),
        "is_active": bool(chat.is_active),
        "latest_message_time": format_datetime_for_chat(latest_at, tz_str) if latest_at else None,
        "estimated_message_count": entry["estimated_message_count"],
        "estimated_chunk_count": entry["estimated_chunk_count"],
    }


def _register_list_chats(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="list_chats",
        description=(
            "List all accessible Telegram groups with chat_id, title, timezone, local current_time, "
            "latest_message_time, and approximate message/chunk counts. Call this before using other "
            "per-group query tools to confirm chat_id and timezone."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_chats(
        keyword: Annotated[
            str | None,
            Field(description="Optional case-insensitive substring filter on group title"),
        ] = None,
        active_only: Annotated[
            bool,
            Field(description="Return only activated groups (is_active=true); defaults to false"),
        ] = False,
    ) -> dict[str, Any]:
        async with ctx.session_factory() as session:
            entries = await ctx.chat_repo.list_chats_with_activity(
                session,
                allowed_chat_ids=ctx.allowed_chat_ids,
                keyword=keyword,
                active_only=active_only,
            )
        chats = [_format_chat_summary(item) for item in entries]
        return {"total": len(chats), "chats": chats}


def _register_search_chat_history(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="search_chat_history",
        description=(
            "Search raw group chat messages by chat_id, time range, optional speaker, and keywords. "
            "Supports ascending/descending ordering and message_id cursor pagination. Timestamps "
            "without a timezone offset are interpreted in the group's timezone."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def search_chat_history(
        chat_id: Annotated[
            int,
            Field(description="Target group chat_id (obtain via list_chats)", ge=_INT64_MIN, le=_INT64_MAX),
        ],
        start_time: Annotated[
            str,
            Field(description="Start timestamp in ISO-8601 (preferably with group offset, e.g. 2026-09-17T00:00:00+08:00)"),
        ],
        end_time: Annotated[
            str,
            Field(description="End timestamp in ISO-8601 (preferably with group offset, e.g. 2026-09-17T23:59:59+08:00)"),
        ],
        speaker_name: Annotated[
            str | None,
            Field(description="Optional speaker display name or username (resolves historical name aliases)"),
        ] = None,
        keywords: Annotated[
            str | None,
            Field(description="Optional case-insensitive substring keyword filter"),
        ] = None,
        limit: Annotated[
            int,
            Field(description="Number of messages to return (1–300, default 50)", ge=1, le=300),
        ] = 50,
        order: Annotated[
            Literal["asc", "desc"],
            Field(description="Sort order by time: 'asc' (oldest first, default) or 'desc' (newest first)"),
        ] = "asc",
        after_message_id: Annotated[
            int | None,
            Field(description="Optional forward pagination cursor: return messages with message_id > this value", ge=1, le=_INT64_MAX),
        ] = None,
        before_message_id: Annotated[
            int | None,
            Field(description="Optional backward pagination cursor: return messages with message_id < this value", ge=1, le=_INT64_MAX),
        ] = None,
    ) -> dict[str, Any]:
        _ensure_chat_allowed(ctx, chat_id)
        async with ctx.session_factory() as session:
            resolved_id, title, timezone_str = await _resolve_chat_in_session(ctx, session, chat_id)
            result = await exec_search_chat_history(
                session=session,
                chat_id=resolved_id,
                start_time=start_time,
                end_time=end_time,
                speaker_name=speaker_name,
                keywords=keywords,
                limit=limit,
                order=order,
                after_message_id=after_message_id,
                before_message_id=before_message_id,
                timezone_str=timezone_str,
                message_repo=ctx.message_repo,
                user_repo=ctx.user_repo,
            )
        _raise_if_tool_error(result.get("messages"))
        return {"chat_id": resolved_id, "chat_title": title, "timezone": timezone_str, **result}


def _register_get_message_context(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="get_message_context",
        description="Fetch raw surrounding chat messages before and after a specific anchor message_id in a group.",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_message_context(
        chat_id: Annotated[int, Field(description="Target group chat_id", ge=_INT64_MIN, le=_INT64_MAX)],
        message_id: Annotated[int, Field(description="Anchor message_id (positive integer)", ge=1, le=_INT64_MAX)],
        before_limit: Annotated[
            int | None,
            Field(description="Number of messages to fetch before the anchor (0–50); defaults to limit", ge=0, le=50),
        ] = None,
        after_limit: Annotated[
            int | None,
            Field(description="Number of messages to fetch after the anchor (0–50); defaults to limit", ge=0, le=50),
        ] = None,
        limit: Annotated[
            int,
            Field(description="Shortcut for before/after count (overridden by before_limit/after_limit; default 5, max 50)", ge=0, le=50),
        ] = 5,
    ) -> dict[str, Any]:
        _ensure_chat_allowed(ctx, chat_id)
        actual_before = limit if before_limit is None else before_limit
        actual_after = limit if after_limit is None else after_limit
        async with ctx.session_factory() as session:
            resolved_id, title, timezone_str = await _resolve_chat_in_session(ctx, session, chat_id)
            result = await exec_get_message_context(
                session=session,
                chat_id=resolved_id,
                message_id=message_id,
                before_limit=actual_before,
                after_limit=actual_after,
                timezone_str=timezone_str,
                message_repo=ctx.message_repo,
            )
        _raise_if_tool_error(result)
        return {"chat_id": resolved_id, "chat_title": title, "timezone": timezone_str, **result}


def _register_count_messages_or_events(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="count_messages_or_events",
        description="Count how often a group discussed any of the given keywords within a time range and return representative samples.",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def count_messages_or_events(
        chat_id: Annotated[int, Field(description="Target group chat_id", ge=_INT64_MIN, le=_INT64_MAX)],
        start_time: Annotated[
            str,
            Field(description="Start timestamp in ISO-8601 (preferably with group timezone offset)"),
        ],
        end_time: Annotated[
            str,
            Field(description="End timestamp in ISO-8601 (preferably with group timezone offset)"),
        ],
        keywords: Annotated[
            list[str],
            Field(
                description="List of synonymous or related keywords (1–50 items), e.g. ['lunch', 'dinner', 'food']",
                min_length=1,
                max_length=_MAX_COUNT_KEYWORDS,
            ),
        ],
        speaker_name: Annotated[
            str | None,
            Field(description="Optional speaker display name or username"),
        ] = None,
    ) -> dict[str, Any]:
        clean_keywords = [kw.strip() for kw in keywords if kw and kw.strip()]
        if not clean_keywords:
            raise ToolError("keywords must contain at least one non-empty keyword.")
        _ensure_chat_allowed(ctx, chat_id)
        async with ctx.session_factory() as session:
            resolved_id, title, timezone_str = await _resolve_chat_in_session(ctx, session, chat_id)
            result = await exec_count_messages_or_events(
                session=session,
                chat_id=resolved_id,
                start_time=start_time,
                end_time=end_time,
                keywords=clean_keywords,
                speaker_name=speaker_name,
                timezone_str=timezone_str,
                message_repo=ctx.message_repo,
                user_repo=ctx.user_repo,
            )
        _raise_if_tool_error(result)
        return {"chat_id": resolved_id, "chat_title": title, "timezone": timezone_str, **result}


def _register_search_episodic_memory(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="search_episodic_memory",
        description=(
            "Run hybrid vector + BM25 semantic search over long-term dialogue chunks in a group "
            "(with optional Rerank). Best for recalling past topics, discussions, decisions, or fuzzy events."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def search_episodic_memory(
        chat_id: Annotated[int, Field(description="Target group chat_id", ge=_INT64_MIN, le=_INT64_MAX)],
        query: Annotated[str, Field(description="Semantic search query or core topic")],
        speaker_name: Annotated[
            str | None,
            Field(description="Optional speaker display name or username"),
        ] = None,
        start_time: Annotated[
            str | None,
            Field(description="Optional start timestamp in ISO-8601 to narrow the topic window"),
        ] = None,
        end_time: Annotated[
            str | None,
            Field(description="Optional end timestamp in ISO-8601"),
        ] = None,
        limit: Annotated[
            int,
            Field(description="Number of dialogue chunks to return (1–10, default 5)", ge=1, le=10),
        ] = 5,
    ) -> dict[str, Any]:
        if not query.strip():
            raise ToolError("query must not be empty.")
        _ensure_chat_allowed(ctx, chat_id)
        async with ctx.session_factory() as session:
            resolved_id, title, timezone_str = await _resolve_chat_in_session(ctx, session, chat_id)
        _validate_optional_iso_range(start_time, end_time, timezone_str)
        chunks = await exec_search_episodic_memory_uow(
            session_factory=ctx.session_factory,
            chat_id=resolved_id,
            query=query,
            speaker_name=speaker_name,
            start_time=start_time,
            end_time=end_time,
            limit=limit,
            timezone_str=timezone_str,
            search_service=ctx.search_service,
            user_repo=ctx.user_repo,
        )
        return {
            "chat_id": resolved_id,
            "chat_title": title,
            "timezone": timezone_str,
            "total": len(chunks),
            "chunks": chunks,
        }


def _register_get_user_memory(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="get_user_memory",
        description=(
            "Read stored per-user profile facts, preferences, and active status memories in a specific group. "
            "Respects per-user privacy opt-out settings. Provide user_id or speaker_name."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_user_memory(
        chat_id: Annotated[int, Field(description="Target group chat_id", ge=_INT64_MIN, le=_INT64_MAX)],
        user_id: Annotated[
            int | None,
            Field(description="Optional immutable Telegram user_id", ge=_INT64_MIN, le=_INT64_MAX),
        ] = None,
        speaker_name: Annotated[
            str | None,
            Field(description="Optional speaker display name or username (used when user_id is omitted)"),
        ] = None,
    ) -> dict[str, Any]:
        if user_id is None and not (speaker_name and speaker_name.strip()):
            raise ToolError("Provide either user_id or speaker_name.")
        _ensure_chat_allowed(ctx, chat_id)
        svc = UserMemoryService(
            um_repo=ctx.user_memory_repo,
            gm_repo=ctx.group_memory_repo,
            m_repo=ctx.message_repo,
            u_repo=ctx.user_repo,
        )
        async with ctx.session_factory() as session:
            resolved_id, title, timezone_str = await _resolve_chat_in_session(ctx, session, chat_id)
            chat_obj = await ctx.chat_repo.get_chat(session, resolved_id)
            raw_mode = getattr(chat_obj, "user_memory_mode", None) if chat_obj is not None else None
            if isinstance(raw_mode, str) and not mode_is_enabled(raw_mode):
                return {
                    "chat_id": resolved_id,
                    "chat_title": title,
                    "timezone": timezone_str,
                    "users": [],
                    "note": "User memory is disabled for this group.",
                }
            result = await svc.get_user_memories_for_read(
                session, chat_id=resolved_id, user_id=user_id, speaker_name=speaker_name
            )
        return {"chat_id": resolved_id, "chat_title": title, "timezone": timezone_str, **result}


def _register_get_group_memory(server: MCPServer, ctx: MCPToolContext) -> None:
    @server.tool(
        name="get_group_memory",
        description="Read shared group-level lore, rules, and project context entries maintained for a specific group.",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_group_memory(
        chat_id: Annotated[int, Field(description="Target group chat_id", ge=_INT64_MIN, le=_INT64_MAX)],
        limit: Annotated[
            int, Field(description="Maximum entries to return (1–50, default 30)", ge=1, le=50)
        ] = 30,
    ) -> dict[str, Any]:
        _ensure_chat_allowed(ctx, chat_id)
        async with ctx.session_factory() as session:
            resolved_id, title, timezone_str = await _resolve_chat_in_session(ctx, session, chat_id)
            rows = await ctx.group_memory_repo.list_active(session, resolved_id, limit=limit)
        items = [
            {"memory_id": int(r.id), "category": r.category, "content": r.content}
            for r in rows
        ]
        return {
            "chat_id": resolved_id,
            "chat_title": title,
            "timezone": timezone_str,
            "total": len(items),
            "memories": items,
        }


def register_chat_tools(server: MCPServer, ctx: MCPToolContext) -> None:
    """向 MCPServer 注册全部 7 个只读群聊与记忆查询工具。"""
    _register_list_chats(server, ctx)
    _register_search_chat_history(server, ctx)
    _register_get_message_context(server, ctx)
    _register_count_messages_or_events(server, ctx)
    _register_search_episodic_memory(server, ctx)
    _register_get_user_memory(server, ctx)
    _register_get_group_memory(server, ctx)
