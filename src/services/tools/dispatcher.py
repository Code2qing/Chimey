from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.repositories import (
    MessageRepository,
    UserRepository,
)
from src.services.search import HybridSearchService
from src.services.tools.history import (
    exec_count_messages_or_events,
    exec_get_message_context,
    exec_search_chat_history,
)
from src.services.tools.memory import (
    exec_search_episodic_memory,
)
from src.services.tools.web_search import WebSearchService, exec_web_search


def _parse_int(val: Any, default: int | None = None) -> int | None:
    try:
        return int(val) if val is not None else default
    except (ValueError, TypeError):
        return default


async def _handle_search_chat_history(
    session: AsyncSession,
    chat_id: int,
    args: dict[str, Any],
    timezone_str: str,
    message_repo: MessageRepository | None,
    user_repo: UserRepository | None,
) -> dict[str, Any]:
    raw_limit = _parse_int(args.get("limit"))
    limit_val = 50 if raw_limit is None else raw_limit
    order_val = str(args.get("order") or args.get("sort_order") or "asc").strip().lower()
    return await exec_search_chat_history(
        session=session,
        chat_id=chat_id,
        start_time=args.get("start_time", ""),
        end_time=args.get("end_time", ""),
        speaker_name=args.get("speaker_name"),
        keywords=args.get("keywords"),
        limit=limit_val,
        order=order_val,
        after_message_id=_parse_int(args.get("after_message_id")),
        before_message_id=_parse_int(args.get("before_message_id")),
        timezone_str=timezone_str,
        message_repo=message_repo,
        user_repo=user_repo,
    )


async def _handle_get_message_context(
    session: AsyncSession,
    chat_id: int,
    args: dict[str, Any],
    timezone_str: str,
    message_repo: MessageRepository | None,
) -> dict[str, Any]:
    raw_id = args.get("message_id")
    message_id = _parse_int(raw_id)
    if message_id is None or message_id <= 0:
        return {"error": "Invalid or missing message_id parameter. Must be a positive integer."}

    raw_limit = _parse_int(args.get("limit"))
    fallback_limit = 5 if raw_limit is None else raw_limit
    raw_before = args.get("before_limit")
    if raw_before is None:
        raw_before = args.get("before")
    raw_after = args.get("after_limit")
    if raw_after is None:
        raw_after = args.get("after")

    parsed_before = _parse_int(raw_before)
    before_limit = fallback_limit if parsed_before is None else parsed_before

    parsed_after = _parse_int(raw_after)
    after_limit = fallback_limit if parsed_after is None else parsed_after

    return await exec_get_message_context(
        session=session,
        chat_id=chat_id,
        message_id=message_id,
        before_limit=before_limit,
        after_limit=after_limit,
        timezone_str=timezone_str,
        message_repo=message_repo,
    )


async def _handle_count_messages_or_events(
    session: AsyncSession,
    chat_id: int,
    args: dict[str, Any],
    timezone_str: str,
    message_repo: MessageRepository | None,
    user_repo: UserRepository | None,
) -> dict[str, Any]:
    raw_kw = args.get("keywords", [])
    keywords = [raw_kw] if isinstance(raw_kw, str) else list(raw_kw)
    return await exec_count_messages_or_events(
        session=session,
        chat_id=chat_id,
        start_time=args.get("start_time", ""),
        end_time=args.get("end_time", ""),
        keywords=keywords,
        speaker_name=args.get("speaker_name"),
        timezone_str=timezone_str,
        message_repo=message_repo,
        user_repo=user_repo,
    )


async def _handle_web_search(
    args: dict[str, Any],
    web_search_service: WebSearchService | None,
) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    if not query:
        return {"error": "搜索查询词 (query) 不能为空。"}
    raw_max = _parse_int(args.get("max_results"))
    max_results = settings.WEB_SEARCH_MAX_RESULTS if raw_max is None else raw_max
    return await exec_web_search(
        query=query,
        max_results=max_results,
        web_search_service=web_search_service,
    )


async def dispatch_tool_call(
    session: AsyncSession,
    chat_id: int,
    func_name: str,
    args: dict[str, Any],
    timezone_str: str = "Asia/Shanghai",
    search_service: HybridSearchService | None = None,
    web_search_service: WebSearchService | None = None,
    message_repo: MessageRepository | None = None,
    user_repo: UserRepository | None = None,
) -> Any:
    """工具调度中心（数据安全沙箱：强制后端绑定 chat_id 与 timezone_str，严禁模型传参越权跨群）"""
    args.pop("chat_id", None)

    if func_name == "search_chat_history":
        return await _handle_search_chat_history(
            session, chat_id, args, timezone_str, message_repo, user_repo
        )
    if func_name == "get_message_context":
        return await _handle_get_message_context(session, chat_id, args, timezone_str, message_repo)
    if func_name == "count_messages_or_events":
        return await _handle_count_messages_or_events(
            session, chat_id, args, timezone_str, message_repo, user_repo
        )
    if func_name == "search_episodic_memory":
        raw_limit = _parse_int(args.get("limit"))
        limit_val = 5 if raw_limit is None else raw_limit
        return await exec_search_episodic_memory(
            session=session,
            chat_id=chat_id,
            query=args.get("query", ""),
            speaker_name=args.get("speaker_name"),
            start_time=args.get("start_time"),
            end_time=args.get("end_time"),
            limit=limit_val,
            timezone_str=timezone_str,
            search_service=search_service,
            user_repo=user_repo,
        )
    if func_name == "web_search":
        return await _handle_web_search(args, web_search_service)
    return {"error": f"Unknown tool: {func_name}"}
