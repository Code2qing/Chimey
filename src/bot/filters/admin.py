from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message, TelegramObject

from src.config import settings


class SuperAdminFilter(Filter):
    """判断事件（Message 或 CallbackQuery）是否由超级管理员在私聊中发起"""

    def __init__(self, admin_ids: list[int] | set[int] | None = None):
        self.admin_ids = admin_ids

    async def __call__(self, event: TelegramObject) -> bool:
        if not event:
            return False

        from_user = getattr(event, "from_user", None)
        if not from_user:
            return False

        # 如果是 CallbackQuery，其 chat 位于 callback.message.chat 中
        chat = getattr(event, "chat", None)
        if chat is None and hasattr(event, "message") and event.message:
            chat = getattr(event.message, "chat", None)

        if not chat or chat.type != "private":
            return False

        allowed_ids = set(
            self.admin_ids if self.admin_ids is not None else settings.SUPER_ADMIN_IDS
        )
        return from_user.id in allowed_ids
