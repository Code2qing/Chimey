from aiogram.filters import Filter
from aiogram.types import Message

from src.config import settings


class SuperAdminFilter(Filter):
    """判断消息是否由超级管理员在私聊中发起"""

    def __init__(self, admin_ids: list[int] | set[int] | None = None):
        self.admin_ids = admin_ids

    async def __call__(self, message: Message) -> bool:
        if not message or not message.from_user:
            return False

        if message.chat.type != "private":
            return False

        allowed_ids = set(
            self.admin_ids if self.admin_ids is not None else settings.SUPER_ADMIN_IDS
        )
        return message.from_user.id in allowed_ids
