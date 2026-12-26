from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    MessageRepository,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.utils.timezone import format_datetime_for_chat


class WorkingMemoryMessages(list[dict[str, str]]):
    """兼容 list[dict[str, str]] 的工作记忆列表，同时附带按 message_id 索引的结构化元数据。"""

    items_by_id: dict[int, dict[str, Any]]

    def __init__(
        self,
        messages: list[dict[str, str]],
        items_by_id: dict[int, dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(messages)
        self.items_by_id = dict(items_by_id or {})


def _format_working_memory_items(
    sorted_items: list[dict[str, Any]], timezone_str: str, bot_id: int | None
) -> WorkingMemoryMessages:
    """将按时间排序的消息条目格式化为 OpenAI messages 上下文列表，并保留结构化元数据。"""
    context_messages: list[dict[str, str]] = []
    items_by_id: dict[int, dict[str, Any]] = {}
    for item in sorted_items:
        timestamp_str = format_datetime_for_chat(item["created_at"], timezone_str)
        speaker = item["speaker"]
        msg_id = int(item["message_id"])
        reply_to_id = item.get("reply_to_message_id")
        reply_prefix = f" [reply_to: {reply_to_id}]" if reply_to_id else ""

        is_self = bool(
            item.get("is_self")
            or (bot_id is not None and item.get("user_id") == bot_id)
        )
        is_external_bot = bool(item.get("is_bot") or item.get("is_bot_reply"))
        text = str(item.get("text") or "")
        raw_uid = item.get("user_id")
        user_id = raw_uid if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) else None

        if is_self:
            role = "assistant"
            content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker} (本助手): {text}"
        elif is_external_bot:
            role = "user"
            content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker} [外部Bot]: {text}"
        else:
            role = "user"
            uid_prefix = f" [user_id: {user_id}]" if user_id is not None else ""
            content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}]{uid_prefix} {speaker}: {text}"

        context_messages.append({"role": role, "content": content})
        items_by_id[msg_id] = {
            "message_id": msg_id,
            "reply_to_message_id": int(reply_to_id) if reply_to_id is not None else None,
            "user_id": user_id,
            "speaker": str(speaker or "群友"),
            "text": text,
            "role": role,
            "is_bot": is_self or is_external_bot,
            "is_self": is_self,
            "created_at": item.get("created_at"),
        }
    return WorkingMemoryMessages(context_messages, items_by_id=items_by_id)


class MemoryService:
    """工作记忆装配服务（结合最近流水消息与递归 Reply 引用链树）。"""

    def __init__(
        self,
        recent_limit: int = 15,
        max_reply_depth: int = 5,
        message_repo: MessageRepository = default_message_repo,
    ):
        self.recent_limit = recent_limit
        self.max_reply_depth = max_reply_depth
        self.message_repo = message_repo

    async def get_reply_tree(
        self,
        session: AsyncSession,
        chat_id: int,
        target_message_id: int,
    ) -> list[dict[str, Any]]:
        """使用递归 CTE 向上回溯引用链最多 5 层"""
        return await self.message_repo.get_reply_tree(
            session=session,
            chat_id=chat_id,
            target_message_id=target_message_id,
            max_depth=self.max_reply_depth,
        )

    async def get_recent_messages(
        self,
        session: AsyncSession,
        chat_id: int,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """拉取本群最近 N 条时间线流水消息"""
        fetch_limit = self.recent_limit if limit is None else limit
        return await self.message_repo.get_recent_messages(
            session=session,
            chat_id=chat_id,
            limit=fetch_limit,
        )

    async def build_working_memory(
        self,
        session: AsyncSession,
        chat_id: int,
        reply_to_message_id: int | None = None,
        current_message_id: int | None = None,
        timezone_str: str = "Asia/Shanghai",
        bot_id: int | None = None,
        anchor_message_id: int | None = None,
        anchor_before_limit: int = 5,
        anchor_after_limit: int = 5,
    ) -> list[dict[str, str]]:
        """整合 Reply 引用链树、锚点前后文与最近对话流水，合并去重后组装为 LLM 对话上下文（时区感知本地化）"""
        msg_map: dict[int, dict[str, Any]] = {}

        if reply_to_message_id:
            reply_chain = await self.get_reply_tree(
                session=session,
                chat_id=chat_id,
                target_message_id=reply_to_message_id,
            )
            for item in reply_chain:
                msg_map[item["message_id"]] = item

        if anchor_message_id:
            surrounding_msgs = await self.message_repo.get_surrounding_messages(
                session=session,
                chat_id=chat_id,
                target_message_id=anchor_message_id,
                before_limit=anchor_before_limit,
                after_limit=anchor_after_limit,
            )
            for item in surrounding_msgs:
                msg_map[item["message_id"]] = item

        recent_msgs = await self.get_recent_messages(
            session=session,
            chat_id=chat_id,
        )
        for item in recent_msgs:
            msg_map[item["message_id"]] = item

        if current_message_id:
            msg_map.pop(current_message_id, None)

        sorted_items = sorted(msg_map.values(), key=lambda x: (x["created_at"], x["message_id"]))
        return _format_working_memory_items(sorted_items, timezone_str, bot_id)


memory_service = MemoryService()

__all__ = ["MemoryService", "WorkingMemoryMessages", "memory_service"]
