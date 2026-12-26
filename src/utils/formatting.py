"""发言人名称格式化与会话分块文本拼装公共工具（Single Source of Truth）。"""

from collections.abc import Mapping, Sequence
from typing import Any

from src.utils.timezone import format_datetime_for_chat

DEFAULT_SINGLE_MESSAGE_MAX_LENGTH = 500


def _clean_str(value: Any) -> str:
    """安全提取字符串并去除首尾空白（非 str 一律视为空串）。"""
    return value.strip() if isinstance(value, str) else ""


def format_speaker_label(
    full_name: Any,
    username: Any = None,
    current_full_name: Any = None,
    current_username: Any = None,
) -> str:
    """统一拼接发言人显示名：未改名直接输出现名，改名后输出 '现名 (当时昵称: 旧名)'。"""
    at_time_name = _clean_str(full_name) or _clean_str(username) or "Unknown"
    current_name = _clean_str(current_full_name) or _clean_str(current_username)
    if not current_name or current_name == at_time_name:
        return at_time_name
    if at_time_name == "Unknown":
        return current_name
    return f"{current_name} (当时昵称: {at_time_name})"


def _extract_chunk_message_fields(item: Any) -> tuple[Any, Any, Any, Any, str, str]:
    """从字典、ORM Message 或带现名信息的行对象中提取拼装单行所需字段。"""
    if isinstance(item, Mapping):
        message_id = item.get("message_id")
        reply_to = item.get("reply_to_message_id")
        user_id = item.get("user_id")
        created_at = item.get("created_at")
        speaker = format_speaker_label(
            item.get("full_name"),
            item.get("username"),
            item.get("current_full_name"),
            item.get("current_username"),
        )
        text = item.get("text") or ""
        return message_id, reply_to, user_id, created_at, speaker, str(text)

    message_id = getattr(item, "message_id", None)
    reply_to = getattr(item, "reply_to_message_id", None)
    user_id = getattr(item, "user_id", None)
    created_at = getattr(item, "created_at", None)
    speaker = format_speaker_label(
        getattr(item, "full_name", None),
        getattr(item, "username", None),
        getattr(item, "current_full_name", None),
        getattr(item, "current_username", None),
    )
    text = getattr(item, "text", None) or ""
    return message_id, reply_to, user_id, created_at, speaker, str(text)


def format_chunk_messages(
    messages: Sequence[Any],
    timezone_str: str = "Asia/Shanghai",
    max_single_message_length: int = DEFAULT_SINGLE_MESSAGE_MAX_LENGTH,
    *,
    include_user_id: bool = False,
) -> str:
    """按统一规范将分块内原始消息拼装为可读对话文本（Embedding/Rerank 默认不含 user_id）。"""
    max_len = max_single_message_length
    content_lines: list[str] = []
    for item in messages:
        message_id, reply_to, user_id, created_at, speaker, text_content = (
            _extract_chunk_message_fields(item)
        )
        if max_len > 0 and len(text_content) > max_len:
            text_content = text_content[:max_len] + "...[已截断]"
        time_str = format_datetime_for_chat(created_at, timezone_str)
        reply_prefix = f" [reply_to: {reply_to}]" if reply_to else ""
        uid_prefix = (
            f" [user_id: {user_id}]"
            if include_user_id and isinstance(user_id, int) and not isinstance(user_id, bool)
            else ""
        )
        content_lines.append(
            f"[message_id: {message_id}]{reply_prefix} [{time_str}]{uid_prefix} {speaker}: {text_content}"
        )
    return "\n".join(content_lines)
