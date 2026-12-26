from typing import Any

from src.services.global_config import get_global_config
from src.services.tools.user_memory import (
    DELETE_USER_MEMORY_TOOL_SCHEMA,
    GET_USER_MEMORY_TOOL_SCHEMA,
    SAVE_USER_MEMORY_TOOL_SCHEMA,
)

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_chat_history",
            "description": (
                "Search raw group chat messages by time range, optional speaker, or keywords. "
                "Always pass absolute ISO-8601 timestamps with the group's timezone offset."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {
                        "type": "string",
                        "description": (
                            "Start timestamp in ISO-8601 with the group's timezone offset "
                            "(e.g. 2026-09-17T00:00:00+08:00), computed strictly from the runtime clock"
                        ),
                    },
                    "end_time": {
                        "type": "string",
                        "description": (
                            "End timestamp in ISO-8601 with the group's timezone offset "
                            "(e.g. 2026-09-17T23:59:59+08:00)"
                        ),
                    },
                    "speaker_name": {
                        "type": "string",
                        "description": "Speaker's group display name or username (if specified)",
                    },
                    "keywords": {
                        "type": "string",
                        "description": "Keyword or specific term to match (case-insensitive substring)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            "Number of messages to return (default 50, max 300). For wide time windows "
                            "(hours or a full day) or comprehensive summaries, prefer passing 100–300 "
                            "to avoid missing key messages."
                        ),
                    },
                    "order": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "description": "Sort order by time: 'asc' (oldest first, default) or 'desc' (newest first)",
                        "default": "asc",
                    },
                    "after_message_id": {
                        "type": "integer",
                        "description": (
                            "Optional forward pagination cursor: return only messages with message_id > this value. "
                            "Use with order='asc' when has_more is true by passing the last message_id of the previous page."
                        ),
                    },
                    "before_message_id": {
                        "type": "integer",
                        "description": (
                            "Optional backward pagination cursor: return only messages with message_id < this value. "
                            "Use with order='desc' when has_more is true by passing the last message_id of the previous page."
                        ),
                    },
                },
                "required": ["start_time", "end_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_message_context",
            "description": (
                "Fetch raw surrounding group chat messages before and after a specific anchor message_id. "
                "Useful for reconstructing the full discussion context or follow-up reactions around a message."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "integer",
                        "description": "Target anchor message ID",
                    },
                    "before_limit": {
                        "type": "integer",
                        "description": "Number of messages to fetch before the anchor (default 5, 0–50)",
                        "default": 5,
                        "minimum": 0,
                        "maximum": 50,
                    },
                    "after_limit": {
                        "type": "integer",
                        "description": "Number of messages to fetch after the anchor (default 5, 0–50)",
                        "default": 5,
                        "minimum": 0,
                        "maximum": 50,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Shortcut for before/after count (overridden by before_limit/after_limit; default 5, max 50)",
                        "default": 5,
                        "minimum": 0,
                        "maximum": 50,
                    },
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "count_messages_or_events",
            "description": (
                "Count how often a speaker (or the group) mentioned any of the given keywords within a time range "
                "and return representative sample messages (useful for counting meals, meetings, or recurring events)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {
                        "type": "string",
                        "description": "Start timestamp in ISO-8601 with the group's timezone offset (e.g. 2026-09-17T00:00:00+08:00)",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "End timestamp in ISO-8601 with the group's timezone offset (e.g. 2026-09-17T23:59:59+08:00)",
                    },
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Synonymous or related keywords, e.g. ['lunch', 'dinner', 'ramen'] or ['吃', '饭', '午餐']",
                    },
                    "speaker_name": {
                        "type": "string",
                        "description": "Optional speaker display name or username",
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
            "description": (
                "Run hybrid vector + full-text semantic search over long-term dialogue chunks. "
                "Best for macro topic recall, technical discussions, summaries, or fuzzy past events, "
                "optionally narrowed by a time window."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Semantic search query or core topic",
                    },
                    "speaker_name": {
                        "type": "string",
                        "description": "Optional speaker display name or username",
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Optional start timestamp in ISO-8601 with the group's timezone offset (e.g. 2026-09-01T00:00:00+08:00)",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "Optional end timestamp in ISO-8601 with the group's timezone offset (e.g. 2026-09-17T23:59:59+08:00)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of chunks to return (default 5, max 10)",
                    },
                },
                "required": ["query"],
            },
        },
    },
]

WEB_SEARCH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the public web for up-to-date information, objective facts, news, or documentation. "
            "Use when group chat history cannot answer the question or external knowledge is needed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Concise search keywords or phrase (include key entities or year for higher precision)",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Desired number of results (default 5, max 10)",
                },
            },
            "required": ["query"],
        },
    },
}


def get_tools_schema(
    enable_web_search: bool | None = None,
    *,
    enable_user_memory_read: bool = False,
    enable_user_memory_write: bool = False,
) -> list[dict[str, Any]]:
    """根据配置或入参动态获取工具清单"""
    is_search_enabled = (
        get_global_config().web_search_enabled
        if enable_web_search is None
        else enable_web_search
    )
    tools = list(TOOLS_SCHEMA)
    if is_search_enabled:
        tools.append(WEB_SEARCH_TOOL_SCHEMA)
    if enable_user_memory_read:
        tools.append(GET_USER_MEMORY_TOOL_SCHEMA)
    if enable_user_memory_write:
        tools.append(SAVE_USER_MEMORY_TOOL_SCHEMA)
        tools.append(DELETE_USER_MEMORY_TOOL_SCHEMA)
    return tools
