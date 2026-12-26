"""单次 Agent 问答生命周期内的记忆权限与曝光消息验签上下文。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from src.services.user_memory.constants import (
    DEFAULT_USER_MEMORY_MAX_ITEMS,
    MEMORY_MODE_OFF,
)

_CHUNK_HEADER_MSG_ID_RE = re.compile(
    r"^\[message_id:\s*(\d+)\](?:\s+\[reply_to:\s*\d+\])?\s+\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\]",
    re.MULTILINE,
)


@dataclass(slots=True)
class TurnMemoryContext:
    """单次 Agent 问答生命周期内的记忆权限、单轮限流计数与曝光消息追踪状态。"""

    chat_id: int
    chat_memory_mode: str = MEMORY_MODE_OFF
    max_items: int = DEFAULT_USER_MEMORY_MAX_ITEMS
    sender_user_id: int | None = None
    current_message_id: int | None = None
    current_message_time: datetime | None = None
    allow_write: bool = True
    observed_messages: dict[int, dict[str, Any]] = field(default_factory=dict)
    explicit_writes: int = 0
    inferred_writes: int = 0

    def observe_working_memory(self, recent_context: Any) -> None:
        """收集工作记忆与当前提问消息进入本轮曝光消息验签池。"""
        items_by_id = getattr(recent_context, "items_by_id", None)
        if isinstance(items_by_id, dict):
            for mid, meta in items_by_id.items():
                if isinstance(mid, int):
                    self.observed_messages[mid] = dict(meta)
        if isinstance(self.current_message_id, int) and isinstance(self.sender_user_id, int):
            self.observed_messages[self.current_message_id] = {
                "message_id": self.current_message_id,
                "user_id": self.sender_user_id,
                "is_bot": False,
                "is_self": False,
                "created_at": self.current_message_time or datetime.now(UTC),
            }

    def observe_message_ids(self, message_ids: set[int] | list[int]) -> None:
        """从结构化仓储返回中直接登记真实曝光的消息 ID（防正则欺骗）。"""
        for mid in message_ids:
            if isinstance(mid, int) and not isinstance(mid, bool):
                self.observed_messages.setdefault(mid, {})

    def observe_tool_result(self, func_name: str, result: Any) -> None:
        """将 4 个历史检索工具返回给模型的消息 ID 纳入本轮曝光消息集合。"""
        if func_name in ("search_chat_history", "get_message_context") and isinstance(result, dict):
            for msg in result.get("messages") or ():
                if isinstance(msg, dict) and isinstance(msg.get("message_id"), int):
                    self.observed_messages.setdefault(int(msg["message_id"]), {})
            return
        if func_name == "count_messages_or_events" and isinstance(result, dict):
            for sample in result.get("samples") or ():
                if isinstance(sample, dict) and isinstance(sample.get("message_id"), int):
                    self.observed_messages.setdefault(int(sample["message_id"]), {})
            return
        if func_name == "search_episodic_memory" and isinstance(result, list):
            for chunk in result:
                if not isinstance(chunk, dict):
                    continue
                content = str(chunk.get("content") or "")
                for match in _CHUNK_HEADER_MSG_ID_RE.finditer(content):
                    self.observed_messages.setdefault(int(match.group(1)), {})
