"""MCP 只读群聊检索工具注册（严格 5 个只读工具，不包含 web_search，不做跨群检索）。"""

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
    MessageRepository,
    UserRepository,
)
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import message_repo as default_message_repo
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


def _ensure_chat_allowed(ctx: MCPToolContext, chat_id: int) -> None:
    """统一校验目标 chat_id 是否在 MCP 白名单内。"""
    if ctx.allowed_chat_ids is not None and chat_id not in ctx.allowed_chat_ids:
        raise ToolError(f"无权访问群组 chat_id={chat_id}（不在 MCP_ALLOWED_CHAT_IDS 允许范围内）。")


async def _resolve_chat_in_session(
    ctx: MCPToolContext,
    session: AsyncSession,
    chat_id: int,
) -> tuple[int, str, str]:
    """在已有短只读会话内轻量读取群组元信息（不预加载人设/TTS 关联）。"""
    meta = await ctx.chat_repo.get_chat_metadata(session, chat_id)
    if meta is None:
        raise ToolError(f"群组 chat_id={chat_id} 不存在，请先调用 list_chats 获取可用群组。")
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
        raise ToolError(f"时间格式错误：{exc}") from exc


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
            "获取当前允许访问的所有群组列表，包含 chat_id、群名、时区、群本地当前时间、"
            "最新消息时间以及近似消息/分块数。调用其他聊天查询工具前请先通过本工具确认 chat_id 与时区。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def list_chats(
        keyword: Annotated[
            str | None,
            Field(description="可选群名模糊过滤关键字（不区分大小写）"),
        ] = None,
        active_only: Annotated[
            bool,
            Field(description="是否仅返回已激活 (is_active=true) 的群组，默认 false 返回全部允许群组"),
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
            "按指定群组、时间区间、发言人或关键词检索原始群聊记录。"
            "支持按时间正/倒序及 message_id 游标分页；时间字符串若未带时区偏移将自动按该群时区解析。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def search_chat_history(
        chat_id: Annotated[
            int,
            Field(description="目标群组 ID（可先通过 list_chats 获取）", ge=_INT64_MIN, le=_INT64_MAX),
        ],
        start_time: Annotated[
            str,
            Field(description="起始时间 (ISO-8601，建议带群时区偏移，如 2026-09-17T00:00:00+08:00)"),
        ],
        end_time: Annotated[
            str,
            Field(description="截止时间 (ISO-8601，建议带群时区偏移，如 2026-09-17T23:59:59+08:00)"),
        ],
        speaker_name: Annotated[
            str | None,
            Field(description="发言人的群昵称或用户名（可选，系统会自动通过历史别名表穿透改名）"),
        ] = None,
        keywords: Annotated[
            str | None,
            Field(description="搜索关键词或特定名词（可选，忽略大小写子串匹配）"),
        ] = None,
        limit: Annotated[
            int,
            Field(description="返回消息条数，默认 50，范围 1~300", ge=1, le=300),
        ] = 50,
        order: Annotated[
            Literal["asc", "desc"],
            Field(description="按时间排序方向：'asc' 从旧到新（默认），'desc' 从新到旧"),
        ] = "asc",
        after_message_id: Annotated[
            int | None,
            Field(description="可选正序分页游标：仅返回 message_id 大于该值的后续消息", ge=1, le=_INT64_MAX),
        ] = None,
        before_message_id: Annotated[
            int | None,
            Field(description="可选倒序分页游标：仅返回 message_id 小于该值的历史消息", ge=1, le=_INT64_MAX),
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
        description="以指定的 chat_id 与 message_id 为中心锚点，获取其前后若干条原始群聊上下文。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def get_message_context(
        chat_id: Annotated[int, Field(description="目标群组 ID", ge=_INT64_MIN, le=_INT64_MAX)],
        message_id: Annotated[int, Field(description="目标中心消息 ID（正整数）", ge=1, le=_INT64_MAX)],
        before_limit: Annotated[
            int | None,
            Field(description="获取目标消息之前的历史条数（0~50），未传时回退至 limit", ge=0, le=50),
        ] = None,
        after_limit: Annotated[
            int | None,
            Field(description="获取目标消息之后的后续条数（0~50），未传时回退至 limit", ge=0, le=50),
        ] = None,
        limit: Annotated[
            int,
            Field(description="快捷设置前后获取条数（优先级低于 before_limit / after_limit），默认 5，最大 50", ge=0, le=50),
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
        description="统计指定群组在特定时间段内，涉及一组关键词的发言频次并抽取代表性样本。",
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def count_messages_or_events(
        chat_id: Annotated[int, Field(description="目标群组 ID", ge=_INT64_MIN, le=_INT64_MAX)],
        start_time: Annotated[
            str,
            Field(description="起始时间 (ISO-8601，建议带群时区偏移)"),
        ],
        end_time: Annotated[
            str,
            Field(description="截止时间 (ISO-8601，建议带群时区偏移)"),
        ],
        keywords: Annotated[
            list[str],
            Field(
                description="同义或相关关键词列表（1~50 项），如 ['吃', '饭', '午餐', '晚餐']",
                min_length=1,
                max_length=_MAX_COUNT_KEYWORDS,
            ),
        ],
        speaker_name: Annotated[
            str | None,
            Field(description="发言人昵称或用户名（可选）"),
        ] = None,
    ) -> dict[str, Any]:
        clean_keywords = [kw.strip() for kw in keywords if kw and kw.strip()]
        if not clean_keywords:
            raise ToolError("keywords 必须至少包含一个非空关键词。")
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
            "在指定群组的长期会话分块中执行向量与 BM25 混合语义检索（如启用 Rerank 则自动精排）。"
            "适用于长程话题回顾、方案讨论总结或模糊事件回忆。"
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    async def search_episodic_memory(
        chat_id: Annotated[int, Field(description="目标群组 ID", ge=_INT64_MIN, le=_INT64_MAX)],
        query: Annotated[str, Field(description="语义查询提问或核心话题")],
        speaker_name: Annotated[
            str | None,
            Field(description="特定发言人昵称或用户名（可选）"),
        ] = None,
        start_time: Annotated[
            str | None,
            Field(description="可选起始时间 (ISO-8601)，用于收敛话题时间段"),
        ] = None,
        end_time: Annotated[
            str | None,
            Field(description="可选截止时间 (ISO-8601)"),
        ] = None,
        limit: Annotated[
            int,
            Field(description="返回分块条数，默认 5，范围 1~10", ge=1, le=10),
        ] = 5,
    ) -> dict[str, Any]:
        if not query.strip():
            raise ToolError("查询词 query 不能为空。")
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


def register_chat_tools(server: MCPServer, ctx: MCPToolContext) -> None:
    """向 MCPServer 注册全部 5 个只读群聊查询工具。"""
    _register_list_chats(server, ctx)
    _register_search_chat_history(server, ctx)
    _register_get_message_context(server, ctx)
    _register_count_messages_or_events(server, ctx)
    _register_search_episodic_memory(server, ctx)
