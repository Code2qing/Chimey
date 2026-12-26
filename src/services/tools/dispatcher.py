from typing import Any

from src.db.repositories import (
    MessageRepository,
    UserRepository,
)
from src.db.repositories import message_repo as default_message_repo
from src.db.repositories import user_repo as default_user_repo
from src.db.session import SessionFactory, async_session_factory
from src.services.global_config import get_global_config
from src.services.search import HybridSearchService
from src.services.search import hybrid_search_service as default_search_service
from src.services.tools.history import (
    exec_count_messages_or_events,
    exec_get_message_context,
    exec_search_chat_history,
)
from src.services.tools.memory import exec_search_episodic_memory_uow
from src.services.tools.user_memory import (
    exec_delete_user_memory_uow,
    exec_get_user_memory_uow,
    exec_save_user_memory_uow,
)
from src.services.tools.web_search import WebSearchService, exec_web_search
from src.services.tools.web_search.factory import (
    web_search_service as default_web_search_service,
)
from src.services.user_memory.constants import mode_allows_implicit_capture
from src.services.user_memory.service import TurnMemoryContext


def _parse_int(val: Any, default: int | None = None) -> int | None:
    try:
        return int(val) if val is not None else default
    except (ValueError, TypeError):
        return default


async def _handle_search_chat_history(
    session_factory: SessionFactory,
    chat_id: int,
    args: dict[str, Any],
    timezone_str: str,
    message_repo: MessageRepository,
    user_repo: UserRepository,
) -> dict[str, Any]:
    raw_limit = _parse_int(args.get("limit"))
    limit_val = 50 if raw_limit is None else raw_limit
    order_val = str(args.get("order") or args.get("sort_order") or "asc").strip().lower()
    async with session_factory() as session:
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
    session_factory: SessionFactory,
    chat_id: int,
    args: dict[str, Any],
    timezone_str: str,
    message_repo: MessageRepository,
) -> dict[str, Any]:
    message_id = _parse_int(args.get("message_id"))
    if message_id is None or message_id <= 0:
        return {"error": "Invalid or missing message_id parameter. Must be a positive integer."}

    raw_limit = _parse_int(args.get("limit"))
    fallback_limit = 5 if raw_limit is None else raw_limit
    raw_before = args.get("before_limit") if args.get("before_limit") is not None else args.get("before")
    raw_after = args.get("after_limit") if args.get("after_limit") is not None else args.get("after")

    parsed_before = _parse_int(raw_before)
    before_limit = fallback_limit if parsed_before is None else parsed_before
    parsed_after = _parse_int(raw_after)
    after_limit = fallback_limit if parsed_after is None else parsed_after

    async with session_factory() as session:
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
    session_factory: SessionFactory,
    chat_id: int,
    args: dict[str, Any],
    timezone_str: str,
    message_repo: MessageRepository,
    user_repo: UserRepository,
) -> dict[str, Any]:
    raw_kw = args.get("keywords", [])
    keywords = [raw_kw] if isinstance(raw_kw, str) else list(raw_kw)
    async with session_factory() as session:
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
    web_search_service: WebSearchService,
) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    if not query:
        return {"error": "搜索查询词 (query) 不能为空。"}
    raw_max = _parse_int(args.get("max_results"))
    max_results = get_global_config().web_search_max_results if raw_max is None else raw_max
    return await exec_web_search(
        query=query,
        max_results=max_results,
        web_search_service=web_search_service,
    )


async def dispatch_tool_call(
    session_factory: SessionFactory | None,
    chat_id: int,
    func_name: str,
    args: dict[str, Any],
    timezone_str: str = "Asia/Shanghai",
    search_service: HybridSearchService = default_search_service,
    web_search_service: WebSearchService = default_web_search_service,
    message_repo: MessageRepository = default_message_repo,
    user_repo: UserRepository = default_user_repo,
    turn_memory_ctx: TurnMemoryContext | None = None,
) -> Any:
    """工具调度中心（每个 DB 工具独立短只读/短写会话，外部 HTTP 与工具调用不占连接）"""
    args.pop("chat_id", None)
    if func_name == "web_search":
        return await _handle_web_search(args, web_search_service)

    factory = session_factory or async_session_factory
    if func_name == "search_chat_history":
        return await _handle_search_chat_history(factory, chat_id, args, timezone_str, message_repo, user_repo)
    if func_name == "get_message_context":
        return await _handle_get_message_context(factory, chat_id, args, timezone_str, message_repo)
    if func_name == "count_messages_or_events":
        return await _handle_count_messages_or_events(factory, chat_id, args, timezone_str, message_repo, user_repo)
    if func_name == "search_episodic_memory":
        raw_limit = _parse_int(args.get("limit"))
        include_uid = bool(
            turn_memory_ctx is not None
            and turn_memory_ctx.allow_write
            and mode_allows_implicit_capture(turn_memory_ctx.chat_memory_mode)
        )
        observed_sink: set[int] | None = set() if turn_memory_ctx is not None else None
        chunks_res = await exec_search_episodic_memory_uow(
            session_factory=factory, chat_id=chat_id, query=args.get("query", ""),
            speaker_name=args.get("speaker_name"), start_time=args.get("start_time"),
            end_time=args.get("end_time"), limit=5 if raw_limit is None else raw_limit,
            timezone_str=timezone_str, search_service=search_service, user_repo=user_repo,
            include_user_id=include_uid, observed_ids_sink=observed_sink,
        )
        if turn_memory_ctx is not None and observed_sink:
            turn_memory_ctx.observe_message_ids(observed_sink)
        return chunks_res
    if func_name == "get_user_memory":
        return await exec_get_user_memory_uow(factory, chat_id, args, turn_ctx=turn_memory_ctx)
    if func_name == "save_user_memory":
        return await exec_save_user_memory_uow(factory, turn_memory_ctx, args)
    if func_name == "delete_user_memory":
        return await exec_delete_user_memory_uow(factory, turn_memory_ctx, args)
    return {"error": f"Unknown tool: {func_name}"}
