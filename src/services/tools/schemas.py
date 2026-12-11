from typing import Any

from src.services.global_config import get_global_config

TOOLS_SCHEMA: list[dict[str, Any]] = [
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
                        "description": (
                            "返回消息数量，默认 50，最大 300。当检索时间范围较长（如数小时至全天），"
                            "或用户询问讨论全貌/长线总结时，建议大胆传入 100~300（乃至上限 300），"
                            "以确保完整召回所有关键细节，避免因截断导致漏看重要发言。"
                        ),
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
            "name": "get_message_context",
            "description": "以指定的 message_id 为中心锚点，获取其前后指定条数（前 N 条与后 N 条）的原始群聊上下文。适用于还原某条消息发生时的完整对话语境、了解讨论背景或后续反应。",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": "integer",
                        "description": "目标中心消息的 ID",
                    },
                    "before_limit": {
                        "type": "integer",
                        "description": "获取该消息之前的历史消息条数，默认 5，最小 0，最大 50",
                        "default": 5,
                        "minimum": 0,
                        "maximum": 50,
                    },
                    "after_limit": {
                        "type": "integer",
                        "description": "获取该消息之后的后续消息条数，默认 5，最小 0，最大 50",
                        "default": 5,
                        "minimum": 0,
                        "maximum": 50,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "快捷设置前后获取的消息条数（若同时传入，优先级低于 before_limit 与 after_limit），默认 5，最大 50",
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

WEB_SEARCH_TOOL_SCHEMA: dict[str, Any] = {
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


def get_tools_schema(enable_web_search: bool | None = None) -> list[dict[str, Any]]:
    """根据配置或入参动态获取工具清单"""
    is_search_enabled = (
        get_global_config().web_search_enabled
        if enable_web_search is None
        else enable_web_search
    )
    tools = list(TOOLS_SCHEMA)
    if is_search_enabled:
        tools.append(WEB_SEARCH_TOOL_SCHEMA)
    return tools
