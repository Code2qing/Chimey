from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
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
from src.services.search import HybridSearchService
from src.services.web_fetch import WebFetchService
from src.services.web_search import WebSearchService
from src.utils.timezone import format_datetime_for_chat, parse_iso_with_chat_timezone

# 标准 OpenAI Tools 声明
TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "search_chat_history",
            "description": "按指定时间区间、发言人或关键词检索群内原始聊天记录。必须传入带有当前群时区偏移的绝对 ISO-8601 时间戳。",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {
                        "type": "string",
                        "description": "起始时间 (ISO-8601，必须带有当前群时区偏移，如 2026-09-17T00:00:00+08:00)，由相对时间严格推算",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "截止时间 (ISO-8601，必须带有当前群时区偏移，如 2026-09-17T23:59:59+08:00)",
                    },
                    "speaker_name": {
                        "type": "string",
                        "description": "发言人的群昵称或用户名（若有明确指代）",
                    },
                    "keywords": {
                        "type": "string",
                        "description": "搜索的关键词或特定名词",
                    },
                    "limit": {
                        "type": "integer",
                        "description": ("返回消息数量，默认 50，最大 300。当检索时间范围较长（如数小时至全天），"
                                        "或用户询问讨论全貌/长线总结时，建议大胆传入 100~300（乃至上限 300），"
                                        "以确保完整召回所有关键细节，避免因截断导致漏看重要发言。"),
                    },
                    "order": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "description": "按时间排序方式：'asc' 为按时间正序（从旧到新），'desc' 为按时间倒序（从新到旧），默认 'asc'",
                        "default": "asc",
                    },
                    "after_message_id": {
                        "type": "integer",
                        "description": "可选消息 ID 游标。仅返回大于该 ID 的后续消息。常用于正序 (order='asc') 分页：当 has_more 为 true 时，保持起止时间不变，传入上一批末尾消息的 message_id 即可无缝获取下一页。",
                    },
                    "before_message_id": {
                        "type": "integer",
                        "description": "可选消息 ID 游标。仅返回小于该 ID 的历史消息。常用于倒序 (order='desc') 分页：当 has_more 为 true 时，保持起止时间不变，传入上一批末尾消息的 message_id 即可无缝获取更早消息。",
                    },
                },
                "required": ["start_time", "end_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "count_messages_or_events",
            "description": "统计特定发言人在特定时间段内，涉及某些关键词的发言频次及代表性样本（用于判断吃了几次饭、开了几次会等事件计数）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {
                        "type": "string",
                        "description": "起始时间 (ISO-8601，必须带有当前群时区偏移，如 2026-09-17T00:00:00+08:00)",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "截止时间 (ISO-8601，必须带有当前群时区偏移，如 2026-09-17T23:59:59+08:00)",
                    },
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "同义或相关动作关键词，如统计吃饭传 ['吃', '饭', '午餐', '晚餐', '肯德基', '面']",
                    },
                    "speaker_name": {
                        "type": "string",
                        "description": "发言人姓名或昵称",
                    },
                },
                "required": ["start_time", "end_time", "keywords"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_episodic_memory",
            "description": "在长期会话分块中执行向量与全文混合语义搜索。适用于宏观长程话题、技术方案选型、讨论总结或模糊事件回忆。可结合可选的时间范围进行高效区间收敛。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "语义查询提问或核心话题",
                    },
                    "speaker_name": {
                        "type": "string",
                        "description": "特定发言人昵称或用户名（若有明确指代，可选）",
                    },
                    "start_time": {
                        "type": "string",
                        "description": "起始时间 (ISO-8601，必须带有当前群时区偏移，如 2026-09-01T00:00:00+08:00，可选，用于锁定话题时间段)",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "截止时间 (ISO-8601，必须带有当前群时区偏移，如 2026-09-17T23:59:59+08:00，可选)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "检索条数，默认 5，最大 10",
                    },
                },
                "required": ["query"],
            },
        },
    },
]

WEB_SEARCH_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "通过网络搜索引擎检索互联网最新的外部公共信息、客观事实、新闻时事、技术文档等。当群内历史记录无法满足或问题涉及群外未知知识时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "提炼后的搜索关键词或短语，避免口语化修饰，可包含核心实体名词或年份以提升准确度",
                },
                "max_results": {
                    "type": "integer",
                    "description": "期望返回的检索条数，默认 5，最大 10",
                },
            },
            "required": ["query"],
        },
    },
}

WEB_FETCH_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "web_fetch",
        "description": "抓取并提取指定网页 URL 的正文内容（Markdown 格式）。通常用于通过 web_search 检索到感兴趣的链接后深入阅读网页详情，或当用户直接提供了网页 URL 需要获取其内容时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要抓取和解析正文的网页完整 URL 地址（必须以 http:// 或 https:// 开头）",
                },
                "max_length": {
                    "type": "integer",
                    "description": "期望提取的正文最大字符长度，默认 4000。此长度受系统安全硬上限保护，传入值若超过系统配置将自动截断收敛",
                },
            },
            "required": ["url"],
        },
    },
}


def get_tools_schema(enable_web_search: bool | None = None) -> list[dict[str, Any]]:
    """根据配置或入参动态获取工具清单"""
    is_search_enabled = (
        settings.WEB_SEARCH_ENABLED if enable_web_search is None else enable_web_search
    )
    tools = list(TOOLS_SCHEMA)
    if is_search_enabled:
        tools.append(WEB_SEARCH_TOOL_SCHEMA)
        tools.append(WEB_FETCH_TOOL_SCHEMA)
    return tools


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

    matched_user_ids: list[int] = []
    entity_metadata: dict[str, Any] | None = None

    if speaker_name:
        resolved_users = await u_repo.resolve_user_by_name(session, speaker_name)
        if resolved_users:
            matched_user_ids = [u.user_id for u in resolved_users]
            primary_user = resolved_users[0]
            entity_metadata = {
                "user_id": primary_user.user_id,
                "current_name": primary_user.current_full_name,
                "current_username": primary_user.current_username,
                "historical_names": primary_user.historical_names,
                "historical_usernames": primary_user.historical_usernames,
                "notice": f"用户【{primary_user.current_full_name}】的历史发言可能以其曾用名记录，系统已通过不可变 user_id 完整召回。",
            }

    messages, has_more = await m_repo.search_chat_history(
        session=session,
        chat_id=chat_id,
        start_time=start_time,
        end_time=end_time,
        user_ids=matched_user_ids if matched_user_ids else None,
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
    if has_more and messages:
        last_msg = messages[-1]
        if isinstance(last_msg, dict) and "message_id" in last_msg:
            if order == "desc":
                result["next_before_message_id"] = last_msg["message_id"]
            else:
                result["next_after_message_id"] = last_msg["message_id"]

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

    matched_user_ids: list[int] = []
    entity_metadata: dict[str, Any] | None = None

    if speaker_name:
        resolved_users = await u_repo.resolve_user_by_name(session, speaker_name)
        if resolved_users:
            matched_user_ids = [u.user_id for u in resolved_users]
            primary_user = resolved_users[0]
            entity_metadata = {
                "user_id": primary_user.user_id,
                "current_name": primary_user.current_full_name,
                "historical_names": primary_user.historical_names,
            }

    stats = await m_repo.count_messages_or_events(
        session=session,
        chat_id=chat_id,
        start_time=start_time,
        end_time=end_time,
        keywords=keywords,
        user_ids=matched_user_ids if matched_user_ids else None,
        speaker_name=speaker_name if not matched_user_ids else None,
        timezone_str=timezone_str,
    )
    if entity_metadata:
        stats["entity_resolution"] = entity_metadata
    return stats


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
    """在长期会话分块中执行向量 + 关键词混合检索并精排（支持参与者 user_id、别名展开与时间范围过滤）"""
    service = search_service or HybridSearchService()
    u_repo = user_repo or default_user_repo

    participant_user_id: int | None = None
    alias_names: list[str] | None = None

    if speaker_name:
        resolved_users = await u_repo.resolve_user_by_name(session, speaker_name)
        if resolved_users:
            target_user = resolved_users[0]
            participant_user_id = target_user.user_id
            alias_names = [target_user.current_full_name, *(target_user.historical_names or [])]

    # 解析带时区的时间戳为 UTC Datetime
    st_dt = parse_iso_with_chat_timezone(start_time, timezone_str) if start_time else None
    et_dt = parse_iso_with_chat_timezone(end_time, timezone_str) if end_time else None

    # 根据请求的 final_limit，自适应调大第一阶段粗排候选数（取 max(25, limit * 3)）
    actual_limit = min(limit, 10)
    first_stage_limit = max(25, actual_limit * 3)

    chunks = await service.search(
        session=session,
        chat_id=chat_id,
        query=query,
        participant_user_id=participant_user_id,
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


async def exec_web_fetch(
    url: str,
    max_length: int | None = None,
    web_fetch_service: WebFetchService | None = None,
) -> dict[str, Any]:
    """执行网页正文抓取与提取"""
    service = web_fetch_service or WebFetchService()
    return await service.fetch(url=url, max_length=max_length)


async def dispatch_tool_call(
    session: AsyncSession,
    chat_id: int,
    func_name: str,
    args: dict[str, Any],
    timezone_str: str = "Asia/Shanghai",
    search_service: HybridSearchService | None = None,
    web_search_service: WebSearchService | None = None,
    web_fetch_service: WebFetchService | None = None,
    message_repo: MessageRepository | None = None,
    user_repo: UserRepository | None = None,
) -> Any:
    """工具调度中心（数据安全沙箱：强制后端绑定 chat_id 与 timezone_str，严禁模型传参越权跨群）"""
    # 强制清理并隔离 chat_id，杜绝 prompt 注入或参数伪造
    args.pop("chat_id", None)

    if func_name == "search_chat_history":
        raw_limit = args.get("limit")
        try:
            limit_val = int(raw_limit) if raw_limit is not None else 50
        except (ValueError, TypeError):
            limit_val = 50
        order_val = str(args.get("order") or args.get("sort_order") or "asc").strip().lower()
        raw_after_id = args.get("after_message_id")
        try:
            after_id_val = int(raw_after_id) if raw_after_id is not None else None
        except (ValueError, TypeError):
            after_id_val = None
        raw_before_id = args.get("before_message_id")
        try:
            before_id_val = int(raw_before_id) if raw_before_id is not None else None
        except (ValueError, TypeError):
            before_id_val = None

        return await exec_search_chat_history(
            session=session,
            chat_id=chat_id,
            start_time=args.get("start_time", ""),
            end_time=args.get("end_time", ""),
            speaker_name=args.get("speaker_name"),
            keywords=args.get("keywords"),
            limit=limit_val,
            order=order_val,
            after_message_id=after_id_val,
            before_message_id=before_id_val,
            timezone_str=timezone_str,
            message_repo=message_repo,
            user_repo=user_repo,
        )
    elif func_name == "count_messages_or_events":
        raw_kw = args.get("keywords", [])
        if isinstance(raw_kw, str):
            keywords = [raw_kw]
        else:
            keywords = list(raw_kw)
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
    elif func_name == "search_episodic_memory":
        return await exec_search_episodic_memory(
            session=session,
            chat_id=chat_id,
            query=args.get("query", ""),
            speaker_name=args.get("speaker_name"),
            start_time=args.get("start_time"),
            end_time=args.get("end_time"),
            limit=int(args.get("limit", 5)),
            timezone_str=timezone_str,
            search_service=search_service,
            user_repo=user_repo,
        )
    elif func_name == "web_search":
        query = str(args.get("query", "")).strip()
        if not query:
            return {"error": "搜索查询词 (query) 不能为空。"}
        max_results = int(args.get("max_results", settings.WEB_SEARCH_MAX_RESULTS))
        return await exec_web_search(
            query=query,
            max_results=max_results,
            web_search_service=web_search_service,
        )
    elif func_name == "web_fetch":
        url = str(args.get("url", "")).strip()
        if not url:
            return {"error": "网页地址 (url) 不能为空。"}
        raw_max_len = args.get("max_length")
        try:
            max_len_val = int(raw_max_len) if raw_max_len is not None else None
        except (ValueError, TypeError):
            max_len_val = None
        return await exec_web_fetch(
            url=url,
            max_length=max_len_val,
            web_fetch_service=web_fetch_service,
        )
    else:
        return {"error": f"Unknown tool: {func_name}"}
