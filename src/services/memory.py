from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.repositories import (
    MessageRepository,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.utils.timezone import format_datetime_for_chat


class MemoryService:
    """工作记忆装配服务

    结合最近流水消息（默认 15 条）与递归 Reply 引用链树（CTE 向上回溯最多 5 层），
    保证即便是回复数天前的消息，智能体也能获得完整的上下文因果链。
    """

    def __init__(
        self,
        recent_limit: int = 15,
        max_reply_depth: int = 5,
        message_repo: MessageRepository | None = None,
    ):
        self.recent_limit = recent_limit
        self.max_reply_depth = max_reply_depth
        self.message_repo = message_repo or default_message_repo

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
        fetch_limit = limit or self.recent_limit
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
    ) -> list[dict[str, str]]:
        """整合 Reply 引用链树与最近对话流水，合并去重后组装为 LLM 对话上下文（时区感知本地化）

        自动排除当前正在处理的提问消息 (current_message_id)，彻底防止因异步入库竞态导致 Prompt 中出现重复提问。
        """
        msg_map: dict[int, dict[str, Any]] = {}

        # 1. 如果有回复链，优先提取递归树
        if reply_to_message_id:
            reply_chain = await self.get_reply_tree(
                session, chat_id, reply_to_message_id
            )
            for item in reply_chain:
                msg_map[item["message_id"]] = item

        # 2. 提取本群最近消息
        recent_msgs = await self.get_recent_messages(session, chat_id)
        for item in recent_msgs:
            msg_map[item["message_id"]] = item

        # 3. 严格剔除当前提问消息本身（当前提问由 AgentService 在末尾作为唯一最新 user 消息传入）
        if current_message_id:
            msg_map.pop(current_message_id, None)

        # 4. 按时间正序重排
        sorted_items = sorted(msg_map.values(), key=lambda x: x["created_at"])

        # 5. 组装为标准 OpenAI messages 字典列表，清晰区分普通群友、外部Bot与本助手三类角色
        context_messages: list[dict[str, str]] = []
        for item in sorted_items:
            timestamp_str = format_datetime_for_chat(item["created_at"], timezone_str)
            speaker = item["speaker"]
            msg_id = item["message_id"]
            reply_to_id = item.get("reply_to_message_id")
            reply_prefix = f" [reply_to: {reply_to_id}]" if reply_to_id else ""

            is_self = bool(
                item.get("is_self")
                or (bot_id is not None and item.get("user_id") == bot_id)
            )
            is_bot = bool(item.get("is_bot") or item.get("is_bot_reply"))

            if is_self:
                role = "assistant"
                content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker} (本助手): {item['text']}"
            elif is_bot:
                role = "user"
                speaker = f"{speaker} [外部Bot]"
                content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker}: {item['text']}"
            else:
                role = "user"
                content = f"[message_id: {msg_id}]{reply_prefix} [{timestamp_str}] {speaker}: {item['text']}"

            context_messages.append({"role": role, "content": content})

        return context_messages
